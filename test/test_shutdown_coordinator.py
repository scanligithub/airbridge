"""Deterministic pure-Python shutdown coordinator tests."""
from __future__ import annotations
import threading
import unittest
from shutdown_coordinator import ShutdownCoordinator

class IPC:
    def __init__(self,log,results=None):
        self.log=log; self.results=list(results or [{"stopped":True}]); self._server=None; self._server_thread=None; self.security_store=None
    def begin_shutdown(self): self.log.append("http.begin")
    def wait_for_shutdown(self,timeout=None): self.log.append("http.wait"); return self.results.pop(0)
class Broker:
    def __init__(self,log): self.log=log; self._closed=False; self._heartbeat_threads=set()
    def begin_shutdown(self): self.log.append("broker.begin")
    def wait_for_idle(self,timeout=None): self.log.append("broker.wait"); return True
    def close(self,timeout=None): self.log.append("broker.close"); self._closed=True; return True
class Worker:
    def __init__(self,log,drain=True,stop=True):
        self.log=log; self.drain=drain; self.stop_ok=stop; self.ser=None; self._resource_finalize_error=None
        self.request_broker=Broker(log); self.request_tracker=type("T",(),{"_records":{},"_lock":threading.RLock()})()
    def begin_shutdown(self): self.log.append("worker.begin")
    def wait_for_idle(self,timeout=None): self.log.append("worker.wait"); return self.drain
    def stop(self,timeout=None): self.log.append("worker.stop"); return self.stop_ok
    def is_alive(self): return False
class Tests(unittest.TestCase):
    def test_order_and_idempotency(self):
        log=[]; w=Worker(log); c=ShutdownCoordinator(ipc=IPC(log),worker=w)
        self.assertTrue(c.shutdown()["stopped"])
        self.assertEqual(log,["http.begin","http.wait","worker.begin","worker.wait","worker.stop","broker.begin","broker.wait","broker.close"])
        c.shutdown(); self.assertEqual(log.count("http.begin"),1)
    def test_http_block_stops_before_worker_and_retries(self):
        log=[]; c=ShutdownCoordinator(ipc=IPC(log,[{"stopped":False,"error":"busy"},{"stopped":True}]),worker=Worker(log))
        self.assertEqual(c.shutdown()["phase"],"http"); self.assertEqual(log,["http.begin","http.wait"])
        self.assertTrue(c.shutdown()["stopped"])
    def test_worker_drain_block_does_not_close_broker(self):
        log=[]; w=Worker(log,drain=False); c=ShutdownCoordinator(ipc=IPC(log),worker=w)
        self.assertEqual(c.shutdown()["phase"],"worker_drain"); self.assertNotIn("broker.begin",log)
        w.drain=True; self.assertTrue(c.shutdown()["stopped"])
    def test_worker_stop_failure_is_retryable(self):
        log=[]; w=Worker(log,stop=False); c=ShutdownCoordinator(ipc=IPC(log),worker=w)
        self.assertEqual(c.shutdown()["phase"],"worker_stop"); self.assertNotIn("broker.begin",log)
        w.stop_ok=True; self.assertTrue(c.shutdown()["stopped"])
    def test_concurrent_calls_serialize(self):
        log=[]; c=ShutdownCoordinator(ipc=IPC(log),worker=Worker(log)); results=[]
        ts=[threading.Thread(target=lambda:results.append(c.shutdown())) for _ in range(4)]
        [t.start() for t in ts]; [t.join(2) for t in ts]
        self.assertTrue(all(r["stopped"] for r in results)); self.assertEqual(log.count("http.begin"),1)
    def test_diagnostics_redacted(self):
        c=ShutdownCoordinator(ipc=IPC([]),worker=Worker([])); r=c.shutdown()
        self.assertNotIn("token",repr(r).lower()); self.assertNotIn("credential",repr(r).lower())
        self.assertIn("resources",r)
if __name__=="__main__": unittest.main()
