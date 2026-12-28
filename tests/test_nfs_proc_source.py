# SPDX-License-Identifier: Apache-2.0
"""Exercise Linux handle implementation under mocked syscalls only; no live proc.

The cases are those of the maintainer's reviewed scope-collector suite,
unchanged, with imports pointed at the SDK copies.
"""

# Standard
import errno
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

# First Party
from kvprobe.nfs_proc_source import AcquisitionError, LinuxHandle, LinuxProcIO


class LinuxHandleTests(unittest.TestCase):
    """Fake every OS descriptor; only owned resources may be closed."""

    def setUp(self) -> None:
        """Replace all proc/FD acquisition with synthetic descriptors."""
        self.pidfd = self.enter(
            patch("kvprobe.nfs_proc_source.os.pidfd_open", return_value=51, create=True)
        )
        self.open = self.enter(patch("kvprobe.nfs_proc_source.os.open", side_effect=[52, 53]))
        self.close = self.enter(patch("kvprobe.nfs_proc_source.os.close"))

    def enter(self, context: object) -> object:
        """Start a test context and schedule its public stop lifecycle."""
        result = context.start()
        self.addCleanup(context.stop)
        return result

    def test_pidfd_precedes_proc_directory(self) -> None:
        """Stable PID lifetime is acquired before any numeric proc path."""
        events = []
        self.pidfd.side_effect = lambda *args: events.append("pidfd") or 51
        self.open.side_effect = lambda name, *args, **kwargs: (
            events.append(str(name)) or (52 if name == "/proc" else 53)
        )
        handle = LinuxHandle(20)
        self.assertEqual(events, ["pidfd", "/proc", "20"])
        handle.close()
        self.assertEqual({c.args[0] for c in self.close.call_args_list}, {51, 52, 53})

    def test_partial_proc_open_closes_only_owned_fds(self) -> None:
        """A proc-dir failure retains actual errno/stage and closes partial pins."""
        self.open.side_effect = [
            52,
            FileNotFoundError(2, "synthetic missing proc directory"),
        ]
        with self.assertRaises(AcquisitionError) as caught:
            LinuxHandle(20)
        self.assertEqual(caught.exception.stage, "proc_dir_open")
        self.assertEqual(caught.exception.errno, 2)
        self.assertEqual({c.args[0] for c in self.close.call_args_list}, {51, 52})

    def test_pidfd_failure_is_exact_stage(self) -> None:
        """ESRCH at pidfd_open is distinguishable from a missing namespace path."""
        self.pidfd.side_effect = ProcessLookupError(3, "synthetic absent PID")
        with self.assertRaises(AcquisitionError) as caught:
            LinuxHandle(20)
        self.assertEqual(caught.exception.stage, "pidfd_open")
        self.open.assert_not_called()
        self.close.assert_not_called()

    def test_text_member_is_fixed_and_bounded(self) -> None:
        """Only proc text members may be opened through the pinned directory."""
        handle = LinuxHandle(20)
        self.open.side_effect = None
        self.open.return_value = 54
        with patch("kvprobe.nfs_proc_source.os.read", side_effect=[b"raw ", b"stat", b""]):
            self.assertEqual(handle.stat(), "raw stat")
        self.assertEqual(self.open.call_args.kwargs["dir_fd"], 53)
        with self.assertRaises(ValueError):
            handle.text("/synthetic/remote/tier-file")
        handle.close()

    def test_oversized_proc_text_closes_read_fd(self) -> None:
        """The per-file guard reports EFBIG without treating partial text valid."""
        handle = LinuxHandle(20)
        self.open.side_effect = None
        self.open.return_value = 54
        with patch("kvprobe.nfs_proc_source.os.read", return_value=b"x" * 65537):
            with self.assertRaises(OSError) as caught:
                handle.status()
        self.assertEqual(caught.exception.errno, errno.EFBIG)
        self.assertIn(54, [c.args[0] for c in self.close.call_args_list])
        handle.close()

    def test_non_utf8_proc_bytes_remain_roundtrippable(self) -> None:
        """Proc comm bytes are retained via surrogateescape rather than discarded."""
        handle = LinuxHandle(20)
        self.open.side_effect = None
        self.open.return_value = 54
        with patch("kvprobe.nfs_proc_source.os.read", side_effect=[b"raw\xffstat", b""]):
            text = handle.stat()
        self.assertEqual(text.encode("utf-8", "surrogateescape"), b"raw\xffstat")
        handle.close()

    def test_namespace_fd_and_label_agree_and_stay_owned(self) -> None:
        """Namespace identity comes from fstat, with a separate observed label."""
        handle = LinuxHandle(20)
        self.open.side_effect = None
        self.open.return_value = 54
        with (
            patch(
                "kvprobe.nfs_proc_source.os.fstat",
                return_value=SimpleNamespace(st_dev=7, st_ino=77),
            ),
            patch("kvprobe.nfs_proc_source.os.readlink", return_value="mnt:[77]"),
        ):
            namespace = handle.namespace()
        self.assertEqual((namespace.device, namespace.inode), (7, 77))
        self.assertNotIn(54, [c.args[0] for c in self.close.call_args_list])
        handle.close()
        self.assertIn(54, [c.args[0] for c in self.close.call_args_list])

    def test_namespace_label_race_is_not_normalized(self) -> None:
        """A changed label reports ESTALE rather than a guessed namespace."""
        handle = LinuxHandle(20)
        self.open.side_effect = None
        self.open.return_value = 54
        with (
            patch(
                "kvprobe.nfs_proc_source.os.fstat",
                return_value=SimpleNamespace(st_dev=7, st_ino=77),
            ),
            patch("kvprobe.nfs_proc_source.os.readlink", return_value="mnt:[88]"),
        ):
            with self.assertRaises(OSError) as caught:
                handle.namespace()
        self.assertEqual(caught.exception.errno, errno.ESTALE)
        handle.close()

    def test_poll_reads_liveness_without_signalling(self) -> None:
        """Empty/exit/error events have distinct liveness outcomes."""
        handle = LinuxHandle(20)
        poll = MagicMock()
        poll.poll.return_value = []
        with (
            patch("kvprobe.nfs_proc_source.select.poll", return_value=poll, create=True),
            patch("kvprobe.nfs_proc_source.select.POLLIN", 1, create=True),
            patch("kvprobe.nfs_proc_source.select.POLLHUP", 16, create=True),
            patch("kvprobe.nfs_proc_source.select.POLLERR", 8, create=True),
            patch("kvprobe.nfs_proc_source.select.POLLNVAL", 32, create=True),
        ):
            self.assertTrue(handle.alive())
            poll.poll.return_value = [(51, 1)]
            self.assertFalse(handle.alive())
            poll.poll.return_value = [(51, 8)]
            with self.assertRaises(OSError):
                handle.alive()
        handle.close()

    def test_no_platform_fallback(self) -> None:
        """Unsupported platforms cannot fall back to numeric PID paths."""
        with patch("kvprobe.nfs_proc_source.sys.platform", "darwin"):
            with self.assertRaises(RuntimeError):
                LinuxProcIO()
