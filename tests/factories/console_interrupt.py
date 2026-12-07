"""tests/factories/console_interrupt.py

Send a child process the interrupt that Ctrl+C sends, on POSIX and on Windows.
"""

import signal
import subprocess
import sys

# Windows cannot send CTRL_C_EVENT to one process: it reaches every process on the sender's
# console, which here would include pytest itself. A child that is to be interrupted therefore
# gets a console of its own (Popen creationflags; 0 elsewhere), and a short-lived helper process
# joins that console to press Ctrl+C there.
OWN_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)

# Run first in the child: "ignore Ctrl+C" is inherited from the parent process, and a person's
# terminal does not have it set.
ACCEPT_CTRL_C = """
import sys
if sys.platform == "win32":
    import ctypes
    ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
"""

_PRESS_CTRL_C = """
import ctypes, sys
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.FreeConsole()
if not kernel32.AttachConsole(int(sys.argv[1])):
    sys.exit("AttachConsole failed: %s" % ctypes.get_last_error())
kernel32.SetConsoleCtrlHandler(None, True)
if not kernel32.GenerateConsoleCtrlEvent(0, 0):
    sys.exit("GenerateConsoleCtrlEvent failed: %s" % ctypes.get_last_error())
"""


def press_ctrl_c(proc: subprocess.Popen) -> None:
    """Interrupt *proc* as Ctrl+C would. Start it with ``creationflags=OWN_CONSOLE``."""
    if sys.platform != "win32":
        proc.send_signal(signal.SIGINT)
        return
    subprocess.run([sys.executable, "-c", _PRESS_CTRL_C, str(proc.pid)], check=True, timeout=60)
