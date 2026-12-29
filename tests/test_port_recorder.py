from tests.conftest import ports_per_program

NETSTAT = """
  TCP    127.0.0.1:49152   127.0.0.1:80     TIME_WAIT     0
  TCP    127.0.0.1:50000   127.0.0.1:80     ESTABLISHED   12
  TCP    [::1]:50001       [::]:0           LISTENING     12
  TCP    127.0.0.1:50001   127.0.0.1:81     ESTABLISHED   12
  TCP    127.0.0.1:8080    0.0.0.0:0        LISTENING     12
  UDP    0.0.0.0:60000     *:*                            7
"""


def test_temporary_ports_are_counted_once_per_program_and_protocol():
    assert ports_per_program(NETSTAT, {"12": "chrome.exe"}).splitlines() == [
        "TCP chrome.exe(12): 2", "TCP ?(0): 1", "UDP ?(7): 1"]
    assert ports_per_program("", {}) == "no temporary port is held"
