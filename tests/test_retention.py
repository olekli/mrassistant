from datetime import date
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock,patch
import tempfile
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from src import mail_retention as retention


class LocalRetention(TestCase):
    def test_calendar_cutoff(self):
        self.assertEqual(retention.cutoff(date(2026,12,13),30), date(2024,6,13))
        self.assertEqual(retention.cutoff(date(2026,8,31),30), date(2024,2,29))
        self.assertEqual(retention.cutoff(date(2025,8,31),30), date(2023,2,28))
        for bad in (0,-1,True,"30"):
            with self.assertRaises(ValueError):
                retention.cutoff(date.today(),bad)

    def test_remote_verification_is_read_only(self):
        client=Mock()
        client.select.return_value=("OK",[])
        client.response.return_value=("UIDVALIDITY",[b"123"])
        client.uid.side_effect=[("OK",[b"3 4"]),("OK",[b"30004"])]
        ids=retention.eligible_remote(client,123,{1,3,30004},date(2024,6,13))
        self.assertEqual(ids,{3,30004})
        client.select.assert_called_once_with("INBOX",readonly=True)
        for args,_ in client.uid.call_args_list:
            self.assertEqual(args[:3],("SEARCH",None,"UID"))
            self.assertEqual(args[-3:],("UNDELETED","BEFORE","13-Jun-2024"))
        with self.assertRaises(ValueError):
            retention.eligible_remote(client,456,{1},date.today())
        self.assertEqual(client.uid.call_count,2)

    def test_retains_unverified_and_out_of_scope_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            inbox=root/"maildir/INBOX"
            cur=inbox/"cur"
            cur.mkdir(parents=True)
            (inbox/".uidvalidity").write_text("55\n4\n")
            state=inbox/".mbsyncstate"
            state.write_text("FarUidValidity 123\nNearUidValidity 55\nMaxPulledUid 10\n\n7 1 S\n8 2 S\n11 3 S\n")
            files=[cur/f"msg,U={n}:2,S" for n in range(1,5)]+[root/"other,U=1:2,S"]
            for p in files:p.touch()
            client=Mock()
            client.select.return_value=("OK",[])
            client.response.return_value=("UIDVALIDITY",[b"123"])
            client.uid.return_value=("OK",[b"7 11"])
            with patch.object(retention,"account",return_value=dict(host='test',user='fixture',**{'pass':'fake'})), \
                 patch.object(retention.imaplib,"IMAP4_SSL") as connect, \
                 patch.object(retention.subprocess,"check_output",return_value=b"\0".join(bytes(p) for p in files)), \
                 patch.object(retention.subprocess,"run") as command:
                connect.return_value.__enter__.return_value=client
                retention.run(root,30,False)
                self.assertTrue(all(p.exists() for p in files))
                retention.run(root,30,True)
                self.assertFalse(files[0].exists())
                self.assertTrue(all(p.exists() for p in files[1:]))
                self.assertTrue(state.exists())
                command.assert_called_once_with(["notmuch","new","--no-hooks","--quiet"],check=True)


if __name__ == "__main__":
    import unittest
    unittest.main()
