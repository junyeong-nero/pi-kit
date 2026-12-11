import asyncio
from pathlib import Path
import re
import sys
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp/word-vba"))

from mcp.server.mcpserver.exceptions import ToolError

import word_vba
from word_vba import (ERROR_MARK, KEPT_OUTPUTS, MESSAGE_MARK, UPDATE_FIELDS_VBA, _call, build_module, check_syntax,
                      com_detail, find_code, outline_code, parse_result, read_stored_output, read_text_code, user_line,
                      vba_text)

VALID = '''Option Explicit
' 주석: If 없이 End If라고 적어도 됨
Private Type Item
    Name As String
End Type
Private Declare PtrSafe Function GetTickCount Lib "kernel32" () As Long
Dim total As Long

Function PiMain() As String
    Dim p As Paragraph, i As Long, s As String, f As Field
    If ActiveDocument Is Nothing Then Exit Function
    If total > 0 Then s = "a" Else s = "b"
    For Each p In ActiveDocument.Paragraphs
        If p.OutlineLevel < 10 Then
            s = s & p.Range.Information(1) & vbTab & _
                p.Range.Text & "If "" Then" ' 문자열 안의 키워드
        ElseIf p.OutlineLevel = 10 Then
            total = total + 1
        Else
            Rem 아무것도 안 함
        End If
        If Not PiTimeLeft() Then Exit For
    Next p
    For i = 1 To 3: total = total + i: Next
    Do While i > 0
        i = i - 1
        If i = 1 Then: Exit Do
    Loop
    With ActiveDocument.Range
        .Find.Execute FindText:="x", Forward:=True
    End With
    Select Case total
        Case Is > 1: s = s & "many"
        Case Else
    End Select
    While False
    Wend
    #If VBA7 Then
    #End If
    If Not f Is Nothing Then Set f = Nothing
    If total >= 1 And total <= 9 Then s = s & "http://x != y // z += 1"
    PiMain = s & Format(Now, "yyyy") & Helper()
Done:
End Function

Private Function Helper(Optional ByVal n As Long = 1) As String
    Const LIMIT As Long = 10
    On Error GoTo Failed
    Helper = "ok"
    Exit Function
Failed:
    Helper = Err.Description
End Function
'''


class WordVbaTest(unittest.TestCase):
    def setUp(self):
        word_vba._outputs.clear()

    def test_module_order_options_shims_code_entry(self):
        code = "Option Explicit\n' 설명\nDim total As Long\nFunction PiMain() As String\n  PiMain = ActiveDocument.Name\nEnd Function"
        module = build_module(code, "PiRun_ab12")
        self.assertNotRegex(module.replace("\r\n", ""), "\n")  # CRLF only
        text = module.replace("\r\n", "\n")
        # Declarations must precede every procedure: Option, the shims' variables, the user's Dim, then procedures
        order = [text.index(s) for s in ("Option Explicit", "' 설명", "Private piMessages", "Dim total",
                                         "Function PiMain", "Private Function MsgBox", "Public Function PiRun_ab12")]
        self.assertEqual(order, sorted(order))
        self.assertIn("Public Function PiRun_ab12(targetName As String, undoName As String, seconds As Long) As String\n"
                      "    Dim result As String\n    piDeadline = Now + seconds / 86400#\n"
                      "    On Error GoTo Failed\n    Documents(targetName).Activate\n", text)
        # PiMain runs inside one undo entry, which is closed on success and on error
        self.assertIn("StartCustomRecord undoName\n    result = CStr(PiMain())\n    Application.UndoRecord.EndCustomRecord", text)
        self.assertIn("If Application.UndoRecord.IsRecordingCustomRecord Then Application.UndoRecord.EndCustomRecord", text)

    def test_entry_point_is_required_and_shims_are_not_redefined(self):
        for code in ("Sub Main()\nEnd Sub", "Function PiMain(x)\nEnd Function", "' Function PiMain()"):
            with self.assertRaisesRegex(ValueError, "PiMain"):
                build_module(code, "PiRun_1")
        build_module("private function pimain() as string\nend function", "PiRun_1")
        with self.assertRaisesRegex(ValueError, "MsgBox"):
            build_module("Function PiMain() As String\nEnd Function\nSub MsgBox(x)\nEnd Sub", "PiRun_1")

    def test_syntax_check_accepts_valid_vba_including_the_mcp_module(self):
        self.assertEqual(check_syntax(VALID), [])
        self.assertEqual(check_syntax(build_module(VALID, "PiRun_ab12")), [])

    def test_syntax_check_reports_line_numbers(self):
        cases = {
            "Function PiMain() As String\n  If x Then\n    PiMain = 1\nEnd Function":
                ["4행: End Function 전에 2행의 If"],
            "Function PiMain() As String\n  For i = 1 To 2\n  End If\n  Next\nEnd Function": ["3행: End If 전에 2행의 For"],
            "End If\nFunction PiMain() As String\nEnd Function": ["1행: End If에 맞는 If"],
            "Function PiMain() As String\n  PiMain = \"abc\nEnd Function": ["2행: 따옴표"],
            "Function PiMain() As String\n  With x\nEnd Function": ["End Function 전에 2행의 With"],
            "Function PiMain() As String\n  Do\nEnd Function\nSub Other()\nEnd Sub": ["2행의 Do"],
            "Function PiMain() As String\n  Else\nEnd Function": ["2행: Else"],
            "Function PiMain() As String\n  PiMain = \"\"\n": ["1행의 Function", "End Function 필요"],
        }
        for code, expected in cases.items():
            issues = "\n".join(check_syntax(code))
            for text in expected:
                self.assertIn(text, issues, code)
        with self.assertRaisesRegex(ValueError, "구문 오류(.|\n)*2행의 If"):
            build_module("Function PiMain() As String\n  If x Then\nEnd Function", "PiRun_1")

    def test_syntax_check_explains_syntax_borrowed_from_other_languages(self):
        cases = {
            "Return s": "Return", "Dim n As Long = 1": "Dim과 함께", "n += 1": "+=", "s &= t": "+=",
            "Continue For": "Continue", "Try": "Try/Catch", "Catch ex As Exception": "Try/Catch",
            "If a != b Then x = 1": "<>", "If a AndAlso b Then x = 1": "And", "x = 1 // 주석": "'",
            "If p = Nothing Then x = 1": "Is Nothing",
        }
        for line, expected in cases.items():
            issues = check_syntax(f"Function PiMain() As String\n    {line}\nEnd Function")
            self.assertEqual(len(issues), 1, line)
            self.assertIn("2행: ", issues[0], line)
            self.assertIn(expected, issues[0], line)
        issues = check_syntax("Function PiMain() As String\n  If a Then\n  Else If b Then\n  End If\nEnd Function")
        self.assertIn("3행: Else If가 아니라 ElseIf", "\n".join(issues))
        self.assertIn('"" 두 개', check_syntax('Function PiMain() As String\n  PiMain = "a\\"b"\nEnd Function')[0])

    def test_module_lines_map_back_to_the_users_code(self):
        code = "Option Explicit\nFunction PiMain() As String\n  PiMain = Foo\nEnd Function"
        module = build_module(code, "PiRun_1").split("\r\n")
        for number, line in enumerate(code.split("\n"), 1):
            self.assertEqual(module[number - 1 if number == 1 else number + 2], line)
            self.assertEqual(user_line(1 if number == 1 else number + 3, code), number)
        self.assertIsNone(user_line(2, code))  # the MCP's own declarations
        self.assertIsNone(user_line(len(module), code))  # the MCP's entry function

    def test_com_error_detail(self):
        class Fake(Exception):
            pass
        with_info = Fake(); with_info.excepinfo = (0, "Word", "컴파일 오류", None, 0, 0); with_info.hresult = -1
        without = Fake(); without.excepinfo = None; without.strerror = "예외가 발생했습니다."; without.hresult = -2147352567
        self.assertEqual(com_detail(with_info), "컴파일 오류")
        self.assertEqual(com_detail(without), "예외가 발생했습니다. (HRESULT -2147352567)")

    def test_result_messages_and_errors(self):
        self.assertEqual(parse_result("한글 결과" + MESSAGE_MARK), {"output": "한글 결과", "total_chars": 5})
        self.assertEqual(parse_result(None)["output"], "")
        self.assertEqual(parse_result("x" + MESSAGE_MARK + "완료\n")["messages"], "완료")
        with self.assertRaisesRegex(ValueError, "VBA 실행 오류 91: 개체 변수(.|\n)*MsgBox 내용:\n시작"):
            parse_result(ERROR_MARK + "91: 개체 변수가 설정되지 않았습니다" + MESSAGE_MARK + "시작\n")

    def test_long_output_is_paged_from_memory(self):
        text = "".join(f"{i:05d}\n" for i in range(3000))  # 18000 chars
        first = parse_result(text + MESSAGE_MARK, 8000)
        self.assertEqual((len(first["output"]), first["total_chars"], first["next_offset"]), (8000, 18000, 8000))
        second = read_stored_output(first["output_id"], first["next_offset"], 8000)
        last = read_stored_output(first["output_id"], second["next_offset"], 8000)
        self.assertEqual(first["output"] + second["output"] + last["output"], text)
        self.assertIsNone(last["next_offset"])
        for _ in range(KEPT_OUTPUTS):
            parse_result("y" * 9000, 8000)
        with self.assertRaisesRegex(ValueError, "output_id"):
            read_stored_output(first["output_id"], 0, 8000)  # only the newest outputs are kept

    def test_stuck_word_call_times_out_and_blocks_until_it_returns(self):
        # Stands in for Word stuck on a VBA compile error dialog until the user closes it.
        dialog_closed = threading.Event()

        async def scenario():
            with self.assertRaisesRegex(ToolError, "PiTimeLeft"):
                await _call(dialog_closed.wait, timeout=0.2)
            with self.assertRaisesRegex(ToolError, "아직 끝나지"):
                await _call(lambda: "next", timeout=1)
            dialog_closed.set()
            await asyncio.sleep(0.2)
            self.assertEqual(await _call(lambda: "next", timeout=1), "next")
            with self.assertRaisesRegex(ToolError, "^PiMain 없음$"):
                await _call(lambda: (_ for _ in ()).throw(ValueError("PiMain 없음")), timeout=1)
            # Any other exception keeps its text instead of SDK 2's bare "Error executing tool"
            with self.assertRaisesRegex(ToolError, "KeyError"):
                await _call(lambda: {}["x"], timeout=1)

        asyncio.run(scenario())

    def test_failure_after_a_timeout_is_told_on_the_next_call(self):
        dialog_closed = threading.Event()

        def compile_error():
            dialog_closed.wait()
            raise ValueError("VBA를 컴파일하지 못해 실행하지 않았습니다")

        async def scenario():
            with self.assertRaises(ToolError):
                await _call(compile_error, timeout=0.2)
            dialog_closed.set()
            await asyncio.sleep(0.2)
            result = await _call(lambda: {"output": "ok"}, timeout=1)
            self.assertIn("컴파일하지 못해", result["previous_run"])
            self.assertNotIn("previous_run", await _call(lambda: {"output": "ok"}, timeout=1))

        asyncio.run(scenario())


def evaluate_vba_text(lines, name):
    """Evaluate the assignments vba_text writes: string literals and ChrW joined with &."""
    units = []
    for line in lines.split("\n"):
        expression = line.strip()[len(name) + 3:]
        for literal, code in re.findall(r'"((?:[^"]|"")*)"|ChrW\((\d+)\)', expression):
            if code:
                units.append(int(code))
            else:
                units.extend(ord(c) for c in literal.replace('""', '"'))
    return b"".join(u.to_bytes(2, "little") for u in units).decode("utf-16-le")


class FixedToolsTest(unittest.TestCase):
    def built_in_codes(self):
        return [outline_code(3), read_text_code(12, None, None, None), read_text_code(1, 40, None, None),
                read_text_code(None, None, 2, None), read_text_code(None, None, 2, 5),
                find_code('한글 "따옴표" ^p 😀', True, False, True, 10, 30), UPDATE_FIELDS_VBA]

    def test_built_in_vba_passes_the_syntax_check_and_stays_ascii(self):
        for code in self.built_in_codes():
            self.assertEqual(check_syntax(code), [], code)
            build_module(code, "PiRun_1")
            self.assertTrue(code.isascii(), code)  # VBA keeps module source in the ANSI code page
            self.assertTrue(all(len(line) < 1023 for line in code.split("\n")))
            self.assertNotIn("{", code)  # every placeholder filled

    def test_strings_go_into_vba_without_losing_characters(self):
        for text in ['한글 "인용" 검색', "a" * 255, "가" * 255, "줄\n바꿈\t탭 😀", '"']:
            lines = vba_text("what", text)
            self.assertTrue(lines.isascii())
            self.assertTrue(all(len(line) < 1023 for line in lines.split("\n")))
            self.assertEqual(check_syntax(f"Function PiMain() As String\n{lines}\nEnd Function"), [])
            self.assertEqual(evaluate_vba_text(lines, "what"), text)

    def test_arguments_are_filled_in_and_checked(self):
        self.assertIn("If level <= 3 Then", outline_code(3))
        section = read_text_code(12, None, None, None)
        self.assertIn("doc.Paragraphs(12)", section)
        self.assertIn("last = 0", section)  # 0 = up to the end of the heading's section
        self.assertIn("last = 40", read_text_code(1, 40, None, None))
        self.assertIn("last = 2\n", read_text_code(None, None, 2, None))  # end_page defaults to start_page
        found = find_code("x", True, False, True, 9999, -5)
        self.assertIn(".MatchCase = True", found)
        self.assertIn(".MatchWholeWord = False", found)
        self.assertIn(".MatchWildcards = True", found)
        self.assertIn("If found <= 500 Then", found)
        self.assertIn("before = r.Start - 0", found)
        for args, message in [((None, None, None, None), "하나만"), ((1, None, 1, None), "하나만"),
                              ((5, 4, None, None), "end_paragraph"), ((0, None, None, None), "1부터"),
                              ((None, None, 3, 2), "end_page"), ((1, None, None, 2), "end_page"),
                              ((None, 2, 1, None), "end_paragraph")]:
            with self.assertRaisesRegex(ValueError, message, msg=args):
                read_text_code(*args)
        for level in (0, 10):
            with self.assertRaisesRegex(ValueError, "max_level"):
                outline_code(level)
        for text in ("", "a" * 256):
            with self.assertRaisesRegex(ValueError, "255"):
                find_code(text, False, False, False, 30, 40)

    def test_update_fields_skips_prompting_fields(self):
        self.assertIn("Case 38, 39\n                        prompts = prompts + 1", UPDATE_FIELDS_VBA)  # ASK, FILLIN
        self.assertIn("NextStoryRange", UPDATE_FIELDS_VBA)

    def test_document_info_reads_counts_without_vba(self):
        count = lambda n: SimpleNamespace(Count=n)
        doc = SimpleNamespace(Name="a.docx", FullName=r"C:\a.docx", ReadOnly=True, Saved=True,
                              ComputeStatistics=lambda kind: {2: 12, 0: 3400}[kind], Paragraphs=count(300),
                              Sections=count(2), Tables=count(4), Fields=count(9), TablesOfContents=count(1),
                              Comments=count(0), Revisions=count(5), TrackRevisions=-1, InlineShapes=count(3),
                              Shapes=count(0), ProtectionType=1)
        with mock.patch.object(word_vba, "_word"), mock.patch.object(word_vba, "_target", return_value=doc):
            info = word_vba._document_info(None)
        self.assertEqual((info["pages"], info["words"], info["paragraphs"], info["revisions"]), (12, 3400, 300, 5))
        self.assertEqual((info["track_revisions"], info["protection"]), (True, "comments only"))

    def test_server_lists_the_fixed_tools(self):
        async def names():
            return sorted(tool.name for tool in await word_vba.create_server().list_tools())
        self.assertEqual(asyncio.run(names()), ["close_document", "document_info", "find_text", "get_outline",
                                                "list_documents", "open_document", "read_output", "read_text",
                                                "run_vba", "update_fields"])


class FakeWindow:
    def __init__(self, visible):
        self.Visible = visible


class FakeDocument:
    def __init__(self, app, path, read_only, visible):
        self.app, self.FullName, self.Path = app, path, str(Path(path).parent)
        self.Name, self.ReadOnly, self.Saved, self.saves = Path(path).name, read_only, True, 0
        self.window = FakeWindow(visible)
        self.Windows = FakeCollection([self.window])

    def Save(self):
        self.saves += 1
        self.Saved = True

    def Close(self, option):
        self.app.docs.remove(self)


class FakeCollection:
    def __init__(self, items):
        self.items = items

    @property
    def Count(self):
        return len(self.items)

    def __call__(self, index):
        return self.items[index - 1]


class FakeWord:
    def __init__(self):
        self.docs, self.opened, self.quit = [], [], False
        self.DisplayAlerts, self.AutomationSecurity, self.Visible = -1, 1, True
        self.Documents = FakeCollection(self.docs)
        self.Documents.Open = self.open

    def open(self, *args):
        self.opened.append((args, self.DisplayAlerts, self.AutomationSecurity))
        doc = FakeDocument(self, args[0], args[2], args[11])
        self.docs.append(doc)
        return doc

    @property
    def ActiveDocument(self):
        import pywintypes
        visible = [d for d in self.docs if d.window.Visible]
        if not visible:
            raise pywintypes.com_error(-2147352567, "no document", None, None)
        return visible[-1]

    def Quit(self, option):
        self.quit = True


class SilentOpenTest(unittest.TestCase):
    def setUp(self):
        import pywintypes
        import win32com.client
        self.word = FakeWord()
        self.addCleanup(setattr, word_vba, "_own_word", None)
        self.addCleanup(word_vba._opened.clear)
        not_running = pywintypes.com_error(-2147221021, "Operation unavailable", None, None)
        self.enterContext(mock.patch.object(win32com.client, "GetActiveObject", side_effect=not_running))
        self.dispatch = self.enterContext(mock.patch.object(win32com.client, "DispatchEx", return_value=self.word))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(folder) / "보고서.docx")
        Path(self.path).write_bytes(b"")

    def test_opens_hidden_without_prompts_in_a_hidden_word_and_quits_it_after_the_last_close(self):
        opened = word_vba._open_document(self.path, True)
        self.assertEqual(opened, {"document": "보고서.docx", "full_name": self.path, "read_only": True,
                                  "word_started": True})
        self.assertFalse(self.word.Visible)
        args, alerts, security = self.word.opened[0]
        # ConfirmConversions, ReadOnly, AddToRecentFiles, PasswordDocument ... Visible ... NoEncodingDialog
        self.assertEqual((args[1], args[2], args[3], args[4], args[11], args[14]), (False, True, False, "", False, True))
        self.assertEqual((alerts, security), (0, 3))
        self.assertEqual((self.word.DisplayAlerts, self.word.AutomationSecurity), (-1, 1))  # restored
        self.assertEqual(word_vba._open_document(self.path, True)["note"], "이미 열려 있는 문서입니다")
        self.assertEqual(len(self.word.opened), 1)
        listed = word_vba._list_documents()["documents"]
        self.assertEqual([(d["name"], d["active"], d["hidden"]) for d in listed], [("보고서.docx", False, True)])
        with self.assertRaisesRegex(ValueError, "숨겨 연 문서만"):
            word_vba._target(self.word, None)
        self.assertEqual(word_vba._close_document("보고서.docx", None), {"closed": "보고서.docx", "word_quit": True})
        self.assertTrue(self.word.quit)
        self.assertIsNone(word_vba._own_word)

    def test_close_never_drops_unsaved_changes_silently(self):
        word_vba._open_document(self.path, False)
        doc = self.word.docs[0]
        doc.Saved = False
        with self.assertRaisesRegex(ValueError, "save=true"):
            word_vba._close_document(self.path, None)
        doc.ReadOnly = True
        with self.assertRaisesRegex(ValueError, "읽기 전용"):
            word_vba._close_document(self.path, True)
        doc.ReadOnly = False
        word_vba._close_document(self.path, True)
        self.assertEqual(doc.saves, 1)

    def test_disconnect_closes_only_silently_opened_documents_without_saving(self):
        word_vba._open_document(self.path, False)
        self.word.docs[0].Saved = False  # changed by run_vba: discarded
        users = FakeDocument(self.word, str(Path(self.path).with_name("사용자.docx")), False, True)
        self.word.docs.append(users)
        word_vba._close_opened()
        self.assertEqual(self.word.docs, [users])
        self.assertFalse(self.word.quit)  # still holds a document the user opened
        self.assertEqual(word_vba._opened, set())

        word_vba._own_word = self.word
        self.word.docs.remove(users)
        word_vba._open_document(self.path, True)
        word_vba.close_opened_on_exit()
        self.assertEqual((self.word.docs, self.word.quit, word_vba._own_word), ([], True, None))

    def test_missing_file_and_missing_word(self):
        with self.assertRaisesRegex(ValueError, "파일이 없습니다"):
            word_vba._open_document(self.path + ".none", True)
        with self.assertRaisesRegex(ValueError, "open_document"):
            word_vba._list_documents()
        self.dispatch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
