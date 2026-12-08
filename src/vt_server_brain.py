#!/usr/bin/env python3
# coding: utf-8

"""
vt_server_brain
===============

Dispatches the processing to the right underlings. The brain also manages the
various processes and the main cache. Each request is dispatched to its own
process as a **job**.

Jobs have a signature that is based on the task at hand:

    * the **file** it applies to,

    * and the process instruction stack list.

These are serialized (using pickle) and then hashed (in md5) to create the job
signature. The job signature is also used for the name of the cache file.

Everytime a job is submitted, the brain first checks if the file already exists.
If the file exists, it is returned right away. If the file does not exist, then
we check if the job is in the :py:data:`JOBS` list (a managed dictionary). If it is in
the list, then we just reply `'wait'` to the client. If not, then the brain
creates the job and starts the process.

In `'sync'` mode, the dispatcher waits for the process to be completed.

In `'async'` mode (default) it returns right away and sends a `'wait'` message. The client can
send the same request a bit later. If the job is still being processed, the server
sends the same `'wait'` response. If the job is completed, then the job target file
exists and is returned right away.

Individual tasks listed in the task list can have their own cache system, but
they need to manage it themselves.

A :py:class:`Janitor` is scouring the :py:data:`JOBS` list to check on jobs that may be finished,
and remove them from the list.

.. Created on 2020-03-20.
"""

import vt_server_config as vsc
import vt_server_logging as vsl
import vt_server_common_tools as vsct
import vt_server_modules as vsm

import os, datetime, pickle, copy, traceback
import time

from dataclasses import dataclass
# from multiprocessing import Process, Manager, active_children
import multiprocessing as mp
from multiprocessing.context import BaseContext
from multiprocessing.managers import DictProxy, ValueProxy
from multiprocessing.synchronize import Lock as MpLock

from threading import Event, Thread
import subprocess
from enum import IntEnum

import soundfile as sf
import numpy as np

def get_mp_context():
    if "forkserver" in mp.get_all_start_methods():
        return mp.get_context("forkserver")
    return mp.get_context()  # Falls back to OS default (e.g., 'spawn' on Windows)

@dataclass
class BrainState:
    ctx: BaseContext
    jobs: DictProxy
    n_requests: ValueProxy
    lock: MpLock
    modules: dict
    supported_sound_extensions: list

    @classmethod
    def from_context(cls, ctx: BaseContext, supported_sound_extensions: list) -> "BrainState":
        manager = ctx.Manager()
        return cls(
            ctx=ctx,
            jobs=manager.dict(),
            n_requests=manager.Value("i", 0),
            lock=ctx.Lock(),
            modules={},
            supported_sound_extensions=supported_sound_extensions
        )

def init_brain():
    ctx = get_mp_context()
    vsl.LOG.info(f"Initialising VTServer Brain ({ctx.get_start_method()})...")

    supported_sound_extensions = [x.lower() for x in sf.available_formats().keys()]

    return BrainState.from_context(ctx, supported_sound_extensions)

class Janitor():
    """
    The janitor periodically checks the job list to see if there are any finished jobs, and then gets rid of them.
    """

    def __init__(self, brain, interval):
        self.brain = brain
        self.interval = interval
        self.cancel_future_calls = None
        self.call_repeatedly(self.interval)

    def call_repeatedly(self, interval):
        stopped = Event()

        def loop():
            while not stopped.wait(interval): # the first call is in `interval` secs
                self.janitor_job(self.brain)

        vsl.LOG.debug("Starting a janitor...")
        self.thread = Thread(target=loop).start()

        self.cancel_future_calls = stopped.set

    def kill(self):
        vsl.LOG.debug("Let's terminate this janitor...")

        if self.cancel_future_calls is not None:
            self.cancel_future_calls()
        if self.thread is not None and self.thread.is_alive():
            try:
                vsc.LOG.info("Janitor: Thread #%d is not finished. We'll wait %.1f s for it to finish... and then destroy it!" % (self.thread.ident, self.interval))
                self.thread.join(self.interval)
                del self.thread
            except Exception as err:
                vsc.LOG.info("Janitor: Something went wrong while shutting down Thread #%d: %s" % (self.thread.ident, repr(err)))

    @staticmethod
    def janitor_job(brain):
        """
        Checks periodically on the :py:data:`JOBS` list to see if there are any
        process that is finished and needs removing.
        """

        Ps = dict()
        for p in brain.ctx.active_children():
            Ps[p.pid] = p

        vsl.LOG.debug("Janitor: Hi! this is the janitor, I will inspect %d jobs and %d process(es)." % (len(brain.jobs), len(Ps)))

        live_processes = 0
        removed_processes = 0

        for k in list(brain.jobs.keys()):
            if brain.jobs[k]['started_at'] + datetime.timedelta(minutes=10) > datetime.datetime.now():
                # Job is less than 10 min old, we skip
                live_processes += 1
                continue
            elif brain.jobs[k]['finished']:
                del brain.jobs[k]
                removed_processes += 1
            elif (brain.jobs[k]['pid'] is not None) and (brain.jobs[k]['pid'] not in Ps):
                # None is for queries with sub-queries before the main stack is processed
                vsl.LOG.info("Janitor: Job %s terminated without setting its `finished` status to True and is being deleted." % k)
                del brain.jobs[k]
                removed_processes += 1
            else:
                live_processes += 1

        vsl.LOG.debug("Janitor: I found %d live or valid processes and removed %d from the list." % (live_processes, removed_processes))

# Instanciating the janitor for periodic 30s check
#JOB_JANITOR = Janitor(30)
JOB_JANITOR = None # now instantiated manually

def job_signature(req):

    if isinstance(req, dict):
        if 'stack' not in req:
            req['stack'] = list()

        if isinstance(req['file'], list):
            return 'M'+vsct.signature(([job_signature(x) for x in req['file']], req['stack']))
        elif isinstance(req['file'], dict):
            return 'S'+vsct.signature((job_signature(req['file']), req['stack']))
        else:
            return vsct.signature((os.path.abspath(req['file']), req['stack']))
    else:
        # req is a filename
        return vsct.signature((os.path.abspath(req), []))

# def _job_signature_multi(files, stack):
#     signs = list()
#     for x in files:
#         if isinstance(x, dict):
#             signs.append(job_signature(x))
#         else:
#             signs.append(os.path.abspath(x))
#     return 'M'+vsct.signature((" >> ".join(signs), stack))

class QueryInType(IntEnum):
    FILE = 0
    QUERY = 1
    GENERATOR = 2
    LIST = 3

def process(brain, req, force_sync=False):
    """
    Creates jobs (populating the :py:data:`JOBS` list), checks on cache and dispatches processing threads.

    :param req: The query received by the server.
    :type req: dict
    """

    with brain.lock:
        brain.n_requests.value += 1

    if 'mode' not in req:
        req['mode'] = 'async'
    if req['mode'] not in ['sync', 'async', 'hash']:
        return {'out': 'error', 'details': "'mode' has to be 'sync' or 'async' ('%s' provided)" % (req['mode'])}

    if 'file' not in req:
        return {'out': 'error', 'details':  "The 'file' field is missing"}

    if 'stack' not in req:
        req['stack'] = list()

    if 'format' not in req:
        req['format'] = vsc.CONFIG['cacheformat']

    if 'format_options' not in req:
        req['format_options'] = vsc.CONFIG['cacheformatoptions']

    if 'cache' not in req:
        req['cache'] = 730

    if req['cache'] is True or req['cache'] is None:
        req['cache'] = None
    elif req['cache'] is False:
        req['cache'] = (datetime.datetime.now() + datetime.timedelta(hours=1), 1)
    elif isinstance(req['cache'], (int, float)) and req['cache']>=0:
        req['cache'] = (datetime.datetime.now() + datetime.timedelta(hours=req['cache']), req['cache'])
    elif isinstance(req['cache'], tuple) and isinstance(req['cache'][1], (int, float)):
        req['cache'] = (datetime.datetime.now() + datetime.timedelta(hours=req['cache'][1]), req['cache'][1])
    else:
        return {'out': 'error', 'details':  "The 'cache' field could not be interpreted: %s." % repr(req['cache'])}

    if isinstance(req['file'], list): # or (' >> ' in req['file']):
        req['in_type'] = QueryInType.LIST
    elif isinstance(req['file'], dict):
        req['in_type'] = QueryInType.QUERY
    else:
        if req['file'].startswith('@') and req['file'].endswith(')'):
            req['in_type'] = QueryInType.GENERATOR
            return {'out': 'error', 'details': "Generators are not supported yet (%s)." % req['file']}
        else:
            req['in_type'] = QueryInType.FILE

    # TODO: Handle generators for file
    if req['in_type'] == QueryInType.FILE:
        if req['file'].endswith(os.path.sep):
            req['file'] = os.path.abspath(req['file']) + os.path.sep
        else:
            req['file'] = os.path.abspath(req['file'])

        if not os.access(req['file'], os.R_OK):
            vsl.LOG.debug("File '%s' was requested but cannot be accessed." % req['file'])
            return {'out': 'error', 'details': "File '%s' cannot be accessed" % req['file']}

        if (not os.path.isdir(req['file'])) and (os.path.splitext(req['file'])[1].strip('.').lower() not in brain.supported_sound_extensions):
            vsl.LOG.debug("Sound format not supported for '%s'." % (req['file']))
            return {'out': 'error', 'details': "Format of '%s' is not supported." % req['file']}

    #----------------------------
    # From here on, we are ready to call job_signature

    h = job_signature(req)

    vsl.LOG.info("[%s] Processing request: %s" % (h, req))

    if req['mode'] == 'hash':
        return {'out': 'ok', 'details': h}

    out_path = os.path.join(os.path.abspath(vsc.CONFIG['cachefolder']), h[0])
    out_filename = os.path.join(out_path, h+"."+req['format'])


    # First we check if we have this job in the job-list.
    # A caller that needs the result now waits while an identical job is running.
    sync = force_sync or req['mode']=='sync'
    deadline = time.monotonic() + 600
    job = brain.jobs.get(h)
    while sync and job is not None and not job['finished']:
        if time.monotonic() > deadline:
            return {'out': 'error', 'details': "Timed out waiting for job %s" % h}
        time.sleep(0.02)
        job = brain.jobs.get(h)

    if job is not None:
        if not job['finished']:
            return {"out": "wait", "details": "Job started at %s" % job['started_at'].strftime("%m/%d/%Y, %H:%M:%S")}
        if job['out']!='ok':
            return {"out": job['out'], "details": job['details']}
        if os.access(out_filename, os.R_OK):
            try:
                vsct.update_job_file(out_filename)
            except Exception:
                vsl.LOG.warning("[%s] Something went wrong while updating the job-file associated with %s" % (h,out_filename))
            return {"out": "ok", "details": out_filename}
        # Marked ok but the file is gone: regenerate it
        brain.jobs.pop(h, None)

    # If the job was finished, it could be that it's been removed from the job list already, we then check if the file was created already
    elif os.access(out_filename, os.R_OK):
        # The file already exists and is accessible, we return it
        vsl.LOG.debug("[%s] Found %s in cache. Done." % (h, out_filename))
        try:
            vsct.update_job_file(out_filename)
        except:
            vsl.LOG.warning("[%s] Something went wrong while updating the job-file associated with %s" % (h,out_filename))
        return {"out": "ok", "details": out_filename}

    if not os.path.exists(out_path):
        os.makedirs(out_path)

    vsl.LOG.debug("[%s] Adding job to the JOBS list." % h)

    brain.jobs[h] = {'finished': False, 'started_at': datetime.datetime.now(), 'pid': None}

    # if req['in_type'] == QueryInType.QUERY:
    #     vsl.LOG.debug("[%s] Starting sub-query process." % (h))
    #     p = Process(target=subquery_process_async, args=(req, h, out_filename))
    # else:
    if req['in_type'] == QueryInType.LIST:
        proc_target = multi_process_async
    else:
        proc_target = process_async

    p = brain.ctx.Process(target=proc_target, args=(brain, req, h, out_filename))
    p.start()

    with brain.lock:
        j = brain.jobs[h]
        j['pid'] = p.pid
        brain.jobs[h] = j

    vsl.LOG.debug("[%s] Job is running in process %d." % (h, p.pid))

    if req['mode']=='async' and not force_sync:
        return {"out": "wait", "details": "Job started at %s" % brain.jobs[h]['started_at'].strftime("%m/%d/%Y, %H:%M:%S")}
    elif req['mode']=='sync' or force_sync:
        p.join()
        with brain.lock:
            j = brain.jobs[h]
        if 'out' in j:
            output = {"out": j['out'], "details": j['details']}
            with brain.lock:
                brain.jobs.pop(h)
            return output
        else:
            return {'out': 'error', 'details': "Not sure what happened here... JOB=%s" % repr(j)}

def cast_outfile(brain, f, out_filename, req, h):

    vsl.LOG.debug("[%s] Casting `%s` into `%s`" % (h, f, out_filename))

    if os.path.splitext(f)[1] == os.path.splitext(out_filename)[1]:
        try:
            if os.path.exists(out_filename):
                os.remove(out_filename)
            os.symlink(f, out_filename)
            vsct.job_file(out_filename, [f], req['cache'], req['stack'])
        except Exception as err:
            err_msg = "Symlinking '%s' to '%s' failed with error: %s, %s" % (f, out_filename, err, err.output.decode('utf-8'))
            with brain.lock:
                j = brain.jobs[h]
                j['out'] = 'error'
                j['details'] = err_msg
                j['finished'] = True
                brain.jobs[h] = j
            vsl.LOG.critical(err_msg)
            return False
    else:
        if req['format'] == 'mp3':
            try:
                encode_to_format(f, out_filename, req['format'], req['format_options'])
                vsct.job_file(out_filename, [f], req['cache'], req['stack'])
            except Exception as err:
                err_msg = "Encoding of '%s' to format '%s' failed with error: %s, %s" % (f, req['format'], err, err.output.decode('utf-8'))
                with brain.lock:
                    j = brain.jobs[h]
                    j['out'] = 'error'
                    j['details'] = err_msg
                    j['finished'] = True
                    brain.jobs[h] = j
                vsl.LOG.critical(err_msg)
                return False
        else:
            try:
                x, fs = sf.read(f)
                sf.write(out_filename, x, fs)
                vsct.job_file(out_filename, [f], req['cache'], req['stack'])
            except Exception as err:
                err_msg = "Saving of '%s' to '%s' failed with error: %s, %s" % (f, out_filename, err, err.output.decode('utf-8'))
                with brain.lock:
                    j = brain.jobs[h]
                    j['out'] = 'error'
                    j['details'] = err_msg
                    j['finished'] = True
                    brain.jobs[h] = j
                vsl.LOG.critical(err_msg)
                return False

    vsl.LOG.debug("[%s] Casting `%s` into `%s` was successful." % (h, f, out_filename))

    return True

def process_async(brain, req, h, out_filename):
    """
    This is the function that is threaded to run the core of the module. It dispatches
    calls to the appropriate modules, and deals with their cache.

    It also updates the :py:data:`JOB` list when a job is finished, and create a job file
    with some information about the job (useful for cache cleaning).

    If a module takes a `'file'` as argument, the file can be a query. It will be executed in sync mode from the
    current :py:func:`process_async` process.

    Job files are pickled `dict` objects that contain the following fields:

        original_file `[string]`
            The original sound file that the job was based on.

        created_files `[list]`
            The list of files that were created in the process. This includes the final
            sound file, but also intermediate files that may have been necessary to the
            process.

        used_files `[list]`
            If an intermediate file was used, but not created by the current job, it is listed here.

        stack `[dict]`
            The stack that defines the job.

        cache_expiration `[tuple(datetime, float)]` `optional`
            If `None` or missing, the cache does not expire by itself. Otherwise, the field contains
            a date after which the `created_files` can be removed, and a time-delta in hours. Everytime the
            file is accessed, the cache expiration is updated with the time-delta.

    """

    vsl.LOG.debug("[%s] Processing request %s." % (h, repr(req)))

    with brain.lock:
        j = brain.jobs[h]

    # TODO: handle generators for file
    if req['in_type'] == QueryInType.FILE:
        f = req['file']
    elif req['in_type'] == QueryInType.QUERY:
        r = req['file']
        r['format'] = vsc.CONFIG['cacheformat']
        r['format_options'] = vsc.CONFIG['cacheformatoptions']
        o = process(brain, r, force_sync=True)
        if o['out']=='error':
            with brain.lock:
                j = brain.jobs[h]
                j['out'] = 'error'
                j['details'] = o['details']
                j['finished'] = True
                brain.jobs[h] = j
            vsl.LOG.debug("[%s] There was an error while processing the subquery: %s" % (h, j['details']))
            return
        else:
            f = o['details']
    elif req['in_type'] == QueryInType.GENERATOR:
        with brain.lock:
            j = brain.jobs[h]
            j['out'] = 'error'
            j['details'] = "Generators are not supported yet (%s)." % req['file']
            j['finished'] = True
            brain.jobs[h] = j
        vsl.LOG.debug("[%s] %s" % (h, j['details']))
        return

    vsl.LOG.debug("[%s] Going through modules of '%s'" % (h, repr(req['stack'])))

    for i, m in enumerate(req['stack']):

        if 'module' not in m:
            err_msg = "Item %d of the stack does not have a 'module' defined: %s" % (i, repr(m))
            with brain.lock:
                j = brain.jobs[h]
                j['out'] = 'error'
                j['details'] = err_msg
                j['finished'] = True
                brain.jobs[h] = j
            vsl.LOG.critical(err_msg)
            return

        vsl.LOG.debug("[%s] Doing module '%s'" % (h, m['module']))
        if m['module'] in brain.modules:
            try:
                f = process_module(brain, f, m, req['format'], req['cache'])
                vsl.LOG.debug("[%s] Done with module '%s'" % (h, m['module']))

            except Exception as err:
                #err_msg = "Something went wrong while running module '%s' on file '%s': %s" % (m['module'], f, repr(err))
                err_msg = "Something went wrong while running module '%s' on file '%s': %s" % (m['module'], f, traceback.format_exc())
                with brain.lock:
                    j = brain.jobs[h]
                    j['out'] = 'error'
                    j['details'] = err_msg
                    j['finished'] = True
                    brain.jobs[h] = j
                vsl.LOG.critical(err_msg)
                return
        else:
            err_msg = "Calling unknown module '%s' while processing '%s'." % (m['module'], f)
            with brain.lock:
                j = brain.jobs[h]
                j['out'] = 'error'
                j['details'] = err_msg
                j['finished'] = True
                brain.jobs[h] = j
            vsl.LOG.critical(err_msg)
            return

    if cast_outfile(brain, f, out_filename, req, h):
        with brain.lock:
            j = brain.jobs[h]
            j['out'] = 'ok'
            j['details'] = out_filename
            j['finished'] = True
            brain.jobs[h] = j

        vsl.LOG.debug("[%s] Finished with processing the stack." % (h))
    else:
        vsl.LOG.info("[%s] Could not cast the file." % (h))

def multi_process_async(brain, req, h, out_filename):

    vsl.LOG.debug("[%s] Starting multi_process_async..." % (h))

    r = req.copy()
    r['stack'] = []
    hc = job_signature(r)
    concatenated_path = os.path.join(os.path.abspath(vsc.CONFIG['cachefolder']), '_multi_', hc[0])
    concatenated_filename = os.path.join(concatenated_path, hc+"."+vsc.CONFIG['cacheformat'])

    if not os.path.exists(concatenated_path):
        os.makedirs(concatenated_path)

    with brain.lock:
        j = brain.jobs[h]

    if os.access(concatenated_filename, os.R_OK):
        # The file already exists and is accessible, we skip creation
        vsl.LOG.debug("[%s] Found concatenated file '%s' in cache." % (h, concatenated_filename))

    else:

        o = list()
        for i,f in enumerate(req['file']):
            if isinstance(f, dict):
                r = f
                r['format'] = vsc.CONFIG['cacheformat']
                r['format_options'] = vsc.CONFIG['cacheformatoptions']
                o.append(process(brain, r, True))
            elif isinstance(f, str): # This is a file
                o.append( {'out': 'ok', 'details': f} )
            else:
                with brain.lock:
                    j = brain.jobs[h]
                    j['out'] = 'error'
                    j['details'] = "Element %d of multi-query is of unhandled type (%s)." % (i, type(f))
                    j['finished'] = True
                    brain.jobs[h] = j
                vsl.LOG.debug("[%s] Element %d of multi-query is of unhandled type (%s)." % (h, i, type(f)))
                return

        if all([x['out']=='ok' for x in o]):

            vsl.LOG.debug("[%s] All files are ready, now concatenating..." % (h))

            y    = None
            fs_y = None
            for oj in o:
                try:
                    x, fs = sf.read(oj['details'])
                except Exception as e:
                    err = "Error while reading %s...\n%s" % (oj['details'],e)
                    vsl.LOG.debug("[%s] %s" % (h, err))
                    with brain.lock:
                        j = brain.jobs[h]
                        j['out'] = 'error'
                        j['details'] = err
                        j['finished'] = True
                        brain.jobs[h] = j
                    vsl.LOG.debug("[%s] Job is done!" % (h))
                    return

                if y is None:
                    y = x
                    fs_y = fs
                else:
                    if fs!=fs_y:
                        with brain.lock:
                            j = brain.jobs[h]
                            j['out'] = 'error'
                            j['details'] = 'Mismatching sampling frequencies between ['+oj['details']+'] and ['+(", ".join([x['details'] for x in o if x['details']!=oj['details']]))+'])'
                            j['finished'] = True
                            brain.jobs[h] = j
                        vsl.LOG.debug("[%s] File `%s` has a mismatching sampling frequency (%d instead of %d)..." % (h, oj['details'], fs, fs_y))
                        return

                    y = np.concatenate((y, x), axis=0)

            vsl.LOG.debug("[%s] Writing out concatenated sounds to `%s`..." % (h, concatenated_filename))
            sf.write(concatenated_filename, y, fs_y)

        else:
            with brain.lock:
                j = brain.jobs[h]
                j['out'] = 'error'
                j['details'] = "There was an error when processing one of the subqueries."
                j['finished'] = True
                brain.jobs[h] = j
            vsl.LOG.debug("[%s] There was an error when processing one of the subqueries." % (h))
            return


    r = req.copy()
    r['file'] = concatenated_filename
    o = process(brain, r, True)

    if o['out']!='ok':
        with brain.lock:
            j = brain.jobs[h]
            j['out'] = o['out']
            j['details'] = o['details']
            j['finished'] = True
            brain.jobs[h] = j
        vsl.LOG.debug("[%s] Multi-job failed on concatenated file!" % (h))
        return

    if cast_outfile(brain, o['details'], out_filename, req, h):
        with brain.lock:
            j = brain.jobs[h]
            j['out'] = 'ok'
            j['details'] = out_filename
            j['finished'] = True
            brain.jobs[h] = j

        vsl.LOG.debug("[%s] Multi-job is done!" % (h))
    else:
        vsl.LOG.debug("[%s] Casting failed." % (h))


def process_module(brain, f, m, format, cache=None):
    """
    Applying a single module and managing the job-file.

    :param f: The source file (string) or sub-query (dict).

    :param m: The module parameters.

    :param format: The file format the sound needs to be generated into.

    :param cache: The cache expiration policy (either None, by default, or a tuple with a
        date and a number of hours).

    """
    # Do we have this already in cache?
    hm = vsct.signature((os.path.abspath(f), m))
    hm_job = m['module']+'/'+hm

    m = copy.deepcopy(m)

    with brain.lock:
        if hm_job in brain.jobs:
            j = brain.jobs[hm_job]
            already_exists = True
        else:
            j = {
                'finished': False,
                'started_at': datetime.datetime.now(),
                'pid': os.getpid(),
            }
            brain.jobs[hm_job] = j
            already_exists = False

    if already_exists and not j.get('finished'):
        deadline = time.monotonic() + 10.0 # We wait up to 10s
        while time.monotonic() < deadline:
            with brain.lock:
                current = brain.jobs.get(hm_job)
            if not current or current.get('finished'):
                break
            time.sleep(0.01)

    # if hm_job in brain.jobs:
    #     j = brain.jobs[hm_job]
    #     if not j['finished']:
    #         j['lock'].wait(5)
    # else:
    #     j = {'finished': False, 'started_at': datetime.datetime.now(), 'lock': brain.ctx.Event()}
    #     brain.jobs[hm_job] = j

    module_cache_path = os.path.join(os.path.abspath(vsc.CONFIG['cachefolder']), m['module'])
    if format=='mp3':
        # We save in wav first, and will convert to mp3 at the end
        cache_filename = os.path.join(module_cache_path, hm+".wav")
    else:
        cache_filename = os.path.join(module_cache_path, hm+"."+vsc.CONFIG['cacheformat'])

    if not os.path.exists(module_cache_path):
        os.makedirs(module_cache_path)

    if os.access(cache_filename, os.R_OK):
        try:
            vsct.update_job_file(cache_filename)
        except Exception as err:
            vsl.LOG.warning("Something went wrong while updating the job-file associated with %s: %s" % (cache_filename, err))

        f = cache_filename
    else:
        if 'file' in m:
            if type(m['file'])==type(dict()):
                # This is a module that takes a file as argument, and the file is a query
                # We run the query first and substitute the file with the result
                q = copy.deepcopy(m['file'])
            elif type(m['file'])==type(list()):
                q = {'file': copy.deepcopy(m['file']), 'stack': list()}
            else:
                raise Exception("`file` is of type %s, which is not recognized (expecting list or dict)." % (type(m['file'])))

            res = process(brain, q, True)

            if res['out']=='ok':
                m['file'] = res['details']
            else:
                raise Exception(res['details'])

        # Calling the right module
         source_files = list()

        if brain.modules[m['module']].type == 'modifier':
            o = brain.modules[m['module']](f, m, cache_filename, brain)
             source_files = [f]

        elif brain.modules[m['module']].type == 'generator':
            o,  source_files = brain.modules[m['module']](f, m, cache_filename, brain)
            if  source_files is None:
                 source_files = []

        if 'file' in m:
            source_files.append(m['file'])

        vsct.job_file(o, source_files, cache, m)

        f = o

    with brain.lock:
        j = brain.jobs[hm_job]
        # j['lock'].set()
        j['finished'] = True
        brain.jobs[hm_job] = j

    return f

def encode_to_format(in_filename, out_filename, fmt, fmt_options):
    """
    Encodes the file to the required format. This is for formats that are not supported by libsndfile (yet), like mp3.
    """
    if fmt=='mp3':
        if fmt_options is None:
            fmt_options = dict()
        if 'bitrate' not in fmt_options:
            fmt_options['bitrate'] = 160
        cmd = [vsc.CONFIG['lame'], '--noreplaygain', '--cbr', '-b '+str(int(fmt_options['bitrate'])), in_filename, out_filename]

        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


if __name__=="__main__":

    vsc.CONFIG['cachefolder'] = 'test/cache'
    vsc.CONFIG['logfile'] = 'test/vt_server.log'

    if not os.path.exists(vsc.CONFIG['cachefolder']):
        os.makedirs(vsc.CONFIG['cachefolder'])

    vsl.LOG.addHandler(vsl.get_FileHandler(vsc.CONFIG['logfile']))

    # Instanciating the janitor for periodic 30s check
    JOB_JANITOR = Janitor(30)

    # Testing some stuff
    r1 = {'file': "test/Man480.wav", 'stack': [{'module': 'P1', 'params': [1, 123.321321, 65461, 12.0]}, {'module': 'P2'}], 'mode': 'hash'}

    brain = init_brain()
    MODULES = vsm.MODULES

    print(process(brain, r1))

    JOB_JANITOR.kill()

    #print(job_signature(r3))
