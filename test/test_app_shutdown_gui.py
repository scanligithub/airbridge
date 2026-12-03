"""Offscreen tests for asynchronous main-window shutdown."""
from __future__ import annotations
import os, sys, tempfile, time, unittest
from pathlib import Path
GATEWAY_PACKAGE = Path(__file__).resolve().parents[1] / 'mcp_gateway'
if str(GATEWAY_PACKAGE) not in sys.path:
    sys.path.insert(0, str(GATEWAY_PACKAGE))
from unittest.mock import patch
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtCore import QTimer
import airbridge_ui, serial_worker
class Cred:
    def exists(self,_agent): return False
class BrokerStub:
    def __init__(self,*a,**k): pass
class IPCStub:
    def __init__(self,worker,port=8888):
        self.worker=worker; self.port=port; self.security_store=None
        self._server=None; self._server_thread=None; self.outcomes=[{"stopped":True}]; self.calls=0
    def start(self): pass
    def begin_shutdown(self): pass
    def wait_for_shutdown(self,timeout=None):
        self.calls += 1
        return self.outcomes.pop(0)
class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app=QApplication.instance() or QApplication(["AirBridge-GUI-Shutdown"])
    def make_window(self,temp):
        root=Path(temp); env={"USERPROFILE":str(root/"home"),"HOME":str(root/"home"),"APPDATA":str(root/"appdata"),"LOCALAPPDATA":str(root/"local"),"XDG_CONFIG_HOME":str(root/"xdg")}
        ps=[patch.dict(os.environ,env,clear=False),patch("airbridge_mcp_gateway.credential_store.default_credential_store",return_value=Cred()),patch.object(serial_worker.SerialWorker,"start",lambda _s:None),patch.object(serial_worker,"RequestBroker",BrokerStub),patch.object(airbridge_ui,"AntigravityIPCServer",IPCStub)]
        for p in ps: p.start()
        self.addCleanup(lambda:[p.stop() for p in reversed(ps)])
        w=airbridge_ui.AirBridgeMainWindow(); self.addCleanup(w.deleteLater); return w
    def pump(self,pred,timeout=3):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            self.app.processEvents()
            if pred(): return True
            time.sleep(.01)
        self.app.processEvents(); return pred()
    def test_close_nonblocking_and_completes(self):
        with tempfile.TemporaryDirectory() as d:
            w=self.make_window(d); start=time.monotonic(); w.close()
            self.assertLess(time.monotonic()-start,.5); self.assertTrue(w._shutdown_started)
            self.assertTrue(self.pump(lambda:w._shutdown_completed)); self.assertTrue(w._shutdown_result["stopped"])
    def test_signals_do_not_reenable_controls(self):
        with tempfile.TemporaryDirectory() as d:
            w=self.make_window(d); w._shutdown_started=True
            w.btn_send_file.setEnabled(False); w.btn_connect.setEnabled(False); w.combo_ports.setEnabled(False)
            w.on_serial_connected(False,"closed"); w.on_file_aborted("shutdown")
            self.assertFalse(w.btn_send_file.isEnabled()); self.assertFalse(w.btn_connect.isEnabled()); self.assertFalse(w.combo_ports.isEnabled())

    def test_blocked_window_stays_open_and_close_retries_same_coordinator(self):
        with tempfile.TemporaryDirectory() as d:
            w=self.make_window(d)
            w.show()
            w.ipc.outcomes=[{"stopped":False,"error":"test handler still active"},{"stopped":True}]
            coordinator=w._shutdown_coordinator
            with patch.object(QMessageBox,"question",return_value=QMessageBox.No):
                w.close()
                self.assertTrue(self.pump(lambda:w._shutdown_result is not None and not w._shutdown_attempt_active))
                self.assertEqual(w._shutdown_result["state"],"SHUTDOWN_BLOCKED")
                self.assertTrue(w.isVisible())
                self.assertFalse(w.centralWidget().isEnabled())
                w.close()
                self.assertTrue(self.pump(lambda:w._shutdown_completed))
            self.assertIs(w._shutdown_coordinator,coordinator)
            self.assertEqual(w.ipc.calls,2)

    def test_remote_dialog_close_is_independent(self):
        with tempfile.TemporaryDirectory() as d:
            w=self.make_window(d)
            with patch.object(QTimer,"singleShot",lambda *_a,**_k:None):
                dialog=airbridge_ui.RemoteFileDialog(w.worker,w,"test",[".dsn"])
            dialog.close(); self.assertFalse(w._shutdown_started)
if __name__=="__main__": unittest.main()
