"""Bundled stdio MCP that runs agent-written VBA against documents already open in Word.

The code goes into a scratch document that is closed without saving, never into the user's
document or Normal.dotm, so DRM documents stay untouched. stdout is reserved for the MCP protocol.
"""
import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import os
import re
import secrets
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

ERROR_MARK = "\x01PI_VBA_ERROR\x01"
MESSAGE_MARK = "\x03PI_VBA_MESSAGES\x03"
DEFAULT_OUTPUT = 8000
MAX_OUTPUT = 30000
MAX_MESSAGES = 2000
KEPT_OUTPUTS = 5
DEADLINE_MARGIN = 10  # seconds PiTimeLeft keeps for returning before the tool times out
WD_ALERTS_NONE = 0
MSO_AUTOMATION_SECURITY_FORCE_DISABLE = 3  # AutoOpen/Document_Open macros do not run in a silently opened file
SCRATCH_VISIBLE = True  # Run finds macros of the active document only; a hidden document never becomes active
VBOM_HELP = ("Word가 VBA 코드 추가를 막았습니다. Word의 파일 → 옵션 → 보안 센터 → 보안 센터 설정 → 매크로 설정에서 "
             "'VBA 프로젝트 개체 모델에 안전하게 액세스'를 켜고 Word를 다시 시작하세요(회사 보안 정책 확인 후)")

# MsgBox/InputBox wait for a click and freeze Word: same-named module functions shadow them and only collect the text.
SHIM_DECLARATIONS = """Private piMessages As String
Private piDeadline As Date
"""
SHIMS = """Public Function PiTimeLeft() As Boolean
    PiTimeLeft = Now < piDeadline
End Function

Private Function MsgBox(Prompt As Variant, Optional Buttons As Variant, Optional Title As Variant, _
                        Optional HelpFile As Variant, Optional Context As Variant) As Long
    piMessages = piMessages & CStr(Prompt) & vbLf
    MsgBox = 1
End Function

Private Function InputBox(Prompt As Variant, Optional Title As Variant, Optional Default As Variant, _
                          Optional XPos As Variant, Optional YPos As Variant, Optional HelpFile As Variant, _
                          Optional Context As Variant) As String
    piMessages = piMessages & "[InputBox] " & CStr(Prompt) & vbLf
    If Not IsMissing(Default) Then InputBox = CStr(Default)
End Function
"""

# COM objects belong to the thread that made them: every Word call runs on one initialized thread, one at a time.
_executor = ThreadPoolExecutor(max_workers=1, initializer=lambda: __import__("pythoncom").CoInitialize())
_busy = False
_late_error = None  # why a run that outlived its timeout failed, told on the next call
_own_word = None  # hidden Word this MCP started because none was running; quit when its last document closes
_opened = set()  # casefolded FullName of documents open_document opened; closed without saving on disconnect
CLEANUP_TIMEOUT = 30  # seconds to wait for a running call before exiting without cleanup

OPENERS = {"if": "If", "for": "For", "do": "Do", "while": "While", "with": "With", "select": "Select Case",
           "sub": "Sub", "function": "Function", "property": "Property", "type": "Type", "enum": "Enum"}
CLOSERS = {"if": "End If", "for": "Next", "do": "Loop", "while": "Wend", "with": "End With", "select": "End Select",
           "sub": "End Sub", "function": "End Function", "property": "End Property", "type": "End Type",
           "enum": "End Enum"}
PROCEDURE = re.compile(r"^((public|private|friend|static)\s+)*(sub|function|property\s+(get|let|set))\s+\w+")
PROCEDURE_KIND = re.compile(r"(sub|function|property)\b")
# Syntax models borrow from VB.NET, C-like languages or Python; none of it is valid VBA. Strings are blanked first.
NOT_VBA = [
    (r"return\s+\S", "VBA에는 Return 값이 없습니다. 함수이름 = 값 뒤에 Exit Function을 쓰세요"),
    (r"(dim|static)\s.*=", "Dim과 함께 값을 넣을 수 없습니다. Dim x As Long 다음 줄에 x = 1을 쓰세요"),
    (r".*(\s[+\-*/&]=|\+\+)", "+=, -=, &=, ++는 없습니다. x = x + 1, s = s & t처럼 쓰세요"),
    (r"continue\s+(for|do)\b", "Continue는 없습니다. 반복 끝에 레이블(NextItem:)을 두고 GoTo NextItem을 쓰세요"),
    (r"(try|finally|end\s+try|catch(\s+\w+(\s+as\s+[\w.]+)?)?)$",
     "Try/Catch는 없습니다. On Error GoTo Failed와 Failed: 레이블로 처리하세요"),
    (r"else\s+if\b", "Else If가 아니라 ElseIf로 붙여 쓰세요"),
    (r".*(!=|==|\s&&\s|\|\||\bandalso\b|\borelse\b)", "비교는 = 와 <>, 논리는 And·Or·Not을 쓰세요"),
    (r".*//", "주석은 // 가 아니라 ' 로 시작하세요"),
    (r"(?!.*\bset\s+[\w.()]+\s*=\s*nothing\b).*(=|<>)\s*nothing\b", "개체 비교는 Is Nothing, 개체 대입은 Set x = Nothing처럼 Set을 쓰세요"),
]


def _strip_comment(line):
    """Code part of one physical line, and whether a string is left open."""
    in_string = False
    for i, char in enumerate(line):
        if char == '"':
            in_string = not in_string
        elif char == "'" and not in_string:
            return line[:i], False
    code = line.strip()
    if code.lower() == "rem" or code.lower().startswith("rem "):
        return "", False
    return line, in_string


def _statements(text):
    """Split a logical line at ':' outside strings; ':=' is a named argument, not a separator."""
    parts, start, in_string = [], 0, False
    for i, char in enumerate(text):
        if char == '"':
            in_string = not in_string
        elif char == ":" and not in_string and text[i + 1:i + 2] != "=":
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return [p.strip().lower() for p in parts if p.strip()]


def check_syntax(code):
    """Catch the usual compile errors (unclosed blocks, stray closers, open strings) before Word sees the code.

    Conservative on purpose: valid VBA must never be rejected, so only block keywords that start a statement count.
    """
    issues, stack = [], []
    physical = code.replace("\r\n", "\n").split("\n")
    logical, pending, first = [], "", None
    for number, line in enumerate(physical, 1):
        part, open_string = _strip_comment(line)
        if open_string:
            issues.append(f"{number}행: 따옴표(\")가 닫히지 않았습니다(문자열 안의 따옴표는 \\\" 대신 \"\" 두 개)")
            part = part[:part.rfind('"')]
        first = first or number
        if re.search(r"(^|\s)_\s*$", part):
            pending += re.sub(r"_\s*$", " ", part)
            continue
        logical.append((first, pending + part))
        pending, first = "", None
    if pending:
        logical.append((first, pending))

    def close(kind, number):
        if not stack:
            issues.append(f"{number}행: {CLOSERS[kind]}에 맞는 {OPENERS[kind]}이(가) 없습니다")
            return
        if stack[-1][0] == kind:
            stack.pop()
            return
        top, line = stack[-1]
        issues.append(f"{number}행: {CLOSERS[kind]} 전에 {line}행의 {OPENERS[top]}을(를) {CLOSERS[top]}(으)로 닫아야 합니다")
        if any(k == kind for k, _ in stack):
            while stack.pop()[0] != kind:
                pass

    for number, text in logical:
        statements = _statements(text)
        for index, s in enumerate(statements):
            if s.startswith("#"):
                continue
            procedure = PROCEDURE.match(s)
            plain = re.sub(r'"[^"]*"', '""', s)
            hint = next((hint for pattern, hint in NOT_VBA if re.match(pattern, plain)), None)
            end = re.match(r"end\s+(if|sub|function|property|with|select|type|enum)\b", s)
            if procedure and "declare " not in s:
                kind = PROCEDURE_KIND.match(procedure.group(3)).group(1)
                for open_kind, line in stack:
                    issues.append(f"{line}행의 {OPENERS[open_kind]}이(가) 닫히지 않았습니다({CLOSERS[open_kind]} 필요)")
                stack[:] = [(kind, number)]
            elif hint:
                issues.append(f"{number}행: {hint}")
            elif end:
                close(end.group(1), number)
            elif re.match(r"if\b", s):
                # Block If only when Then ends the line: "If x Then: y" is a one-line If
                if re.search(r"\bthen$", s) and index == len(statements) - 1 and not text.rstrip().endswith(":"):
                    stack.append(("if", number))
            elif re.match(r"(elseif|else)\b", s):
                if not stack or stack[-1][0] != "if":
                    issues.append(f"{number}행: Else/ElseIf가 여러 줄 If 블록 밖에 있습니다")
            elif re.match(r"for\b", s):
                stack.append(("for", number))
            elif re.match(r"next\b", s):
                for _ in range(s.count(",") + 1):
                    close("for", number)
            elif re.match(r"do\b", s):
                stack.append(("do", number))
            elif re.match(r"loop\b", s):
                close("do", number)
            elif re.match(r"while\b", s):
                stack.append(("while", number))
            elif re.match(r"wend\b", s):
                close("while", number)
            elif re.match(r"with\b", s):
                stack.append(("with", number))
            elif re.match(r"select\s+case\b", s):
                stack.append(("select", number))
            elif re.match(r"((public|private)\s+)?(type|enum)\s+\w+$", s):
                stack.append((re.search(r"(type|enum)", s).group(1), number))
    for kind, line in stack:
        issues.append(f"{line}행의 {OPENERS[kind]}이(가) 닫히지 않았습니다({CLOSERS[kind]} 필요)")
    return issues[:8]


def _head(lines):
    """Number of leading Option, comment and blank lines."""
    head = 0
    while head < len(lines) and (not lines[head].strip() or lines[head].lstrip().startswith("'")
                                 or lines[head].lstrip().lower().startswith("option ")):
        head += 1
    return head


def user_line(module_line, code):
    """Line of the user's code for a line of the built module, or None inside the MCP's own code."""
    lines = code.replace("\r\n", "\n").rstrip().split("\n")
    head, inserted = _head(lines), SHIM_DECLARATIONS.count("\n") + 1
    if module_line <= head:
        return module_line
    line = module_line - inserted
    return line if head < line <= len(lines) else None
_outputs = OrderedDict()  # Long outputs stay in memory only: DRM document text must not land in files


def build_module(code, entry):
    """Option lines, the shim variables, the user code, the shim functions, then the entry Word runs.

    Module declarations must come before any procedure: the shim variables go right after the user's leading
    Option, comment and blank lines, so the user's own Dim lines still precede every procedure. Application.Run only finds macros of the active document, so Word runs the entry while
    the scratch document is active; the entry then activates the target, groups the changes into one undo entry
    and turns errors into text.
    """
    if not re.search(r"^\s*(Public\s+|Private\s+)?Function\s+PiMain\s*\(\s*\)", code, re.IGNORECASE | re.MULTILINE):
        raise ValueError("code에 인자 없는 Function PiMain() As String이 있어야 합니다")
    if re.search(r"^\s*(Public\s+|Private\s+)?(Function|Sub)\s+(MsgBox|InputBox|PiTimeLeft)\b", code,
                 re.IGNORECASE | re.MULTILINE):
        raise ValueError("MsgBox·InputBox·PiTimeLeft는 MCP가 제공하므로 직접 정의하지 마세요")
    issues = check_syntax(code)
    if issues:
        raise ValueError("VBA 구문 오류(실행 전 검사, Word에는 넣지 않음). 행 번호는 code 기준:\n- "
                         + "\n- ".join(issues))
    lines = code.replace("\r\n", "\n").rstrip().split("\n")
    head = _head(lines)
    return ("\n".join(lines[:head] + [SHIM_DECLARATIONS] + lines[head:] + ["", SHIMS]) + "\n"
            f"Public Function {entry}(targetName As String, undoName As String, seconds As Long) As String\n"
            "    Dim result As String\n"
            "    piDeadline = Now + seconds / 86400#\n"
            "    On Error GoTo Failed\n"
            "    Documents(targetName).Activate\n"
            "    Application.UndoRecord.StartCustomRecord undoName\n"
            "    result = CStr(PiMain())\n"
            "    Application.UndoRecord.EndCustomRecord\n"
            f"    {entry} = result & Chr$(3) & \"PI_VBA_MESSAGES\" & Chr$(3) & piMessages\n"
            "    Exit Function\n"
            "Failed:\n"
            f"    {entry} = Chr$(1) & \"PI_VBA_ERROR\" & Chr$(1) & Err.Number & \": \" & Err.Description _\n"
            "        & Chr$(3) & \"PI_VBA_MESSAGES\" & Chr$(3) & piMessages\n"
            "    If Application.UndoRecord.IsRecordingCustomRecord Then Application.UndoRecord.EndCustomRecord\n"
            "End Function\n").replace("\n", "\r\n")


def page_output(text, max_chars):
    """Return at most max_chars; keep the full text of a longer output for read_output."""
    if len(text) <= max_chars:
        return {"output": text, "total_chars": len(text)}
    output_id = secrets.token_hex(4)
    _outputs[output_id] = text
    while len(_outputs) > KEPT_OUTPUTS:
        _outputs.popitem(last=False)
    return {"output": text[:max_chars], "total_chars": len(text), "output_id": output_id, "next_offset": max_chars,
            "note": f"결과가 {len(text)}자라 앞 {max_chars}자만 보냈습니다. 나머지가 필요할 때만 read_output으로 읽고, "
                    "다음 실행에서는 필요한 부분만 돌려주도록 코드를 줄이세요"}


def parse_result(result, max_chars=DEFAULT_OUTPUT):
    text = "" if result is None else str(result)
    text, _, messages = text.partition(MESSAGE_MARK)
    messages = messages.rstrip("\n")
    if len(messages) > MAX_MESSAGES:
        messages = messages[:MAX_MESSAGES] + "…"
    if text.startswith(ERROR_MARK):
        detail = f"VBA 실행 오류 {text[len(ERROR_MARK):]}"
        raise ValueError(detail + (f"\nMsgBox 내용:\n{messages}" if messages else ""))
    parsed = page_output(text, max_chars)
    if messages:
        parsed["messages"] = messages
    return parsed


def read_stored_output(output_id, offset, max_chars):
    if output_id not in _outputs:
        raise ValueError(f"output_id가 없습니다: {output_id}. 최근 {KEPT_OUTPUTS}개만 보관하며 서버를 다시 시작하면 지워집니다")
    text = _outputs[output_id]
    chunk = text[offset:offset + max_chars]
    following = offset + len(chunk)
    return {"output": chunk, "total_chars": len(text), "offset": offset,
            "next_offset": following if following < len(text) else None}


def _word(start=False):
    """The running Word, else the hidden one this MCP started; start a hidden one only when asked."""
    global _own_word
    import pywintypes
    import win32com.client
    try:
        return win32com.client.GetActiveObject("Word.Application")
    except pywintypes.com_error:
        pass
    if _own_word is not None:
        try:
            _own_word.Documents.Count
            return _own_word
        except pywintypes.com_error:  # the user or the system ended it
            _own_word = None
    if not start:
        raise ValueError("Word가 실행 중이 아닙니다. 문서를 Word로 먼저 열거나 open_document로 여세요")
    _own_word = win32com.client.DispatchEx("Word.Application")
    _own_word.Visible = False
    return _own_word


def _documents(app):
    return [app.Documents(i) for i in range(1, app.Documents.Count + 1)]


def _active(app):
    """ActiveDocument, or None when only hidden documents are open."""
    import pywintypes
    try:
        return app.ActiveDocument if app.Documents.Count else None
    except pywintypes.com_error:
        return None


def _windows(doc):
    return [doc.Windows(i) for i in range(1, doc.Windows.Count + 1)]


def _target(app, document):
    if app.Documents.Count == 0:
        raise ValueError("Word에 열린 문서가 없습니다")
    if not document:
        active = _active(app)
        if active is None:
            raise ValueError("활성 문서가 없습니다(숨겨 연 문서만 있음). document에 이름을 지정하세요")
        return active
    wanted = document.casefold()
    found = [d for d in _documents(app) if wanted in (d.Name.casefold(), d.FullName.casefold())]
    if len(found) != 1:
        raise ValueError(f"문서를 하나로 정할 수 없습니다: {document}. list_documents로 이름을 확인하세요")
    return found[0]


def _list_documents():
    app = _word()
    active = _active(app)
    active = active.FullName if active is not None else None
    return {"documents": [{"name": d.Name, "full_name": d.FullName, "active": d.FullName == active,
                           "saved": bool(d.Saved), "read_only": bool(d.ReadOnly),
                           "hidden": not any(w.Visible for w in _windows(d))} for d in _documents(app)]}


def _open_document(path, read_only):
    """Open a file in a hidden window with no prompts: no alerts, conversion or password dialogs, auto macros."""
    import pythoncom
    path = os.path.abspath(os.path.expandvars(os.path.expanduser(path)))
    if not os.path.isfile(path):
        raise ValueError(f"파일이 없습니다: {path}")
    started = _own_word is None
    app = _word(start=True)
    started = started and app is _own_word
    for doc in _documents(app):
        if doc.FullName.casefold() == path.casefold():
            return {"document": doc.Name, "full_name": doc.FullName, "read_only": bool(doc.ReadOnly),
                    "note": "이미 열려 있는 문서입니다"}
    alerts, security = app.DisplayAlerts, app.AutomationSecurity
    app.DisplayAlerts = WD_ALERTS_NONE
    app.AutomationSecurity = MSO_AUTOMATION_SECURITY_FORCE_DISABLE
    missing = pythoncom.Missing
    try:
        # FileName, ConfirmConversions, ReadOnly, AddToRecentFiles, PasswordDocument, PasswordTemplate, Revert,
        # WritePasswordDocument, WritePasswordTemplate, Format, Encoding, Visible, OpenAndRepair,
        # DocumentDirection, NoEncodingDialog. Empty passwords make a protected file fail instead of asking.
        doc = app.Documents.Open(path, False, read_only, False, "", missing, False, "", missing, 0, missing,
                                 False, False, missing, True)
    finally:
        app.DisplayAlerts = alerts
        app.AutomationSecurity = security
    _opened.add(doc.FullName.casefold())
    return {"document": doc.Name, "full_name": doc.FullName, "read_only": bool(doc.ReadOnly),
            **({"word_started": True} if started else {})}


def _close_document(document, save):
    global _own_word
    app = _word()
    doc = _target(app, document)
    name = doc.Name
    if save is None and not doc.Saved:
        raise ValueError(f"{name}에 저장하지 않은 변경이 있습니다. 저장하려면 save=true, 버리려면 save=false로 다시 부르세요")
    if save and not doc.Saved:
        if doc.ReadOnly or not doc.Path:
            raise ValueError(f"{name}은(는) 읽기 전용이거나 저장된 적 없는 문서라 저장할 수 없습니다")
        doc.Save()
    full_name = doc.FullName.casefold()
    doc.Close(0)  # wdDoNotSaveChanges
    _opened.discard(full_name)
    result = {"closed": name}
    if app is _own_word and app.Documents.Count == 0:
        app.Quit(0)
        _own_word = None
        result["word_quit"] = True
    return result


def _run_vba(code, document, undo_name, seconds, max_chars):
    import pywintypes
    entry = "PiRun_" + secrets.token_hex(4)
    module_code = build_module(code, entry)
    app = _word()
    target = _target(app, document)
    original = _active(app)  # the document the user is looking at gets the focus back afterwards
    alerts, screen = app.DisplayAlerts, app.ScreenUpdating
    app.ScreenUpdating = False  # the scratch window must be active for Run; keep it from flashing
    # A hidden document never becomes ActiveDocument: show its window while PiMain runs, hide it again after
    hidden = [w for w in _windows(target) if not w.Visible]
    scratch = app.Documents.Add("", False, 0, SCRATCH_VISIBLE)  # Template, NewTemplate, DocumentType, Visible
    try:
        for window in hidden:
            window.Visible = True
        try:
            module = scratch.VBProject.VBComponents.Add(1)  # vbext_ct_StdModule
        except (pywintypes.com_error, AttributeError):
            raise ValueError(VBOM_HELP) from None
        module.Name = "PiMcp_" + entry[6:]
        module.CodeModule.AddFromString(module_code)
        scratch.Activate()
        app.DisplayAlerts = WD_ALERTS_NONE
        try:
            result = app.Run(f"{module.Name}.{entry}", target.FullName, undo_name, max(1, seconds - DEADLINE_MARGIN))
        except pywintypes.com_error as error:
            # Runtime errors come back as text from the entry, so a failing Run means the module did not compile
            line = _compile_error_line(app, module.Name)
            where = user_line(line, code) if line else None
            raise ValueError("VBA를 컴파일하지 못해 실행하지 않았습니다(구문·컴파일 오류). "
                             f"Word 메시지: {com_detail(error)}. "
                             + (f"오류 위치: code {where}행. " if where else "")
                             + "확인할 것: 선언하지 않은 변수(Option Explicit), 괄호·따옴표, 함수 호출 괄호 사용, "
                             "Word에 없는 속성·메서드 이름, As String을 돌려주는 PiMain") from None
    finally:
        app.DisplayAlerts = alerts
        scratch.Close(0)  # wdDoNotSaveChanges
        try:
            for window in hidden:
                window.Visible = False
        except pywintypes.com_error:  # closed by the VBA code
            pass
        try:
            (original or target).Activate()
        except pywintypes.com_error:  # closed by the VBA code
            try:
                target.Activate()
            except pywintypes.com_error:
                pass
        app.ScreenUpdating = screen
    return {"document": target.Name, **parse_result(result, max_chars)}


PROTECTION = {-1: "none", 0: "revisions only", 1: "comments only", 2: "form fields only", 3: "read only"}


def _document_info(document):
    """A few COM calls, so no VBA: works even when access to the VBA project is blocked."""
    doc = _target(_word(), document)
    return {"document": doc.Name, "full_name": doc.FullName, "read_only": bool(doc.ReadOnly), "saved": bool(doc.Saved),
            "pages": doc.ComputeStatistics(2), "words": doc.ComputeStatistics(0),  # wdStatisticPages, wdStatisticWords
            "paragraphs": doc.Paragraphs.Count, "sections": doc.Sections.Count, "tables": doc.Tables.Count,
            "fields": doc.Fields.Count, "tables_of_contents": doc.TablesOfContents.Count,
            "comments": doc.Comments.Count, "revisions": doc.Revisions.Count,
            "track_revisions": bool(doc.TrackRevisions), "inline_shapes": doc.InlineShapes.Count,
            "shapes": doc.Shapes.Count, "protection": PROTECTION.get(doc.ProtectionType, doc.ProtectionType)}


def vba_text(name, text):
    """VBA lines that set the string variable name to text.

    A VBA module keeps its source in the ANSI code page, so anything outside printable ASCII goes in as ChrW of
    its UTF-16 units instead of turning into '?'; short lines stay under VBA's line length limit.
    """
    pieces, plain = [], ""
    data = text.encode("utf-16-le")
    for unit in (int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)):
        if 32 <= unit < 127 and len(plain) < 80:
            plain += '""' if unit == 34 else chr(unit)
            continue
        if plain:
            pieces.append(f'"{plain}"')
            plain = ""
        if 32 <= unit < 127:
            plain = '""' if unit == 34 else chr(unit)
        else:
            pieces.append(f"ChrW({unit})")
    if plain:
        pieces.append(f'"{plain}"')
    lines = [f'    {name} = ""']
    for i in range(0, len(pieces), 20):
        lines.append(f"    {name} = {name} & " + " & ".join(pieces[i:i + 20]))
    return "\n".join(lines)


# Built-in VBA for the fixed tools: ASCII only (see vba_text), Option Explicit, and no Word constants by name.
TEXT_HELPERS = """
Private Function CleanText(ByVal s As String) As String
    s = Replace(s, vbCr & Chr(7), vbTab)
    s = Replace(s, Chr(7), vbTab)
    s = Replace(s, vbCr, vbLf)
    s = Replace(s, Chr(11), vbLf)
    s = Replace(s, Chr(12), vbLf)
    CleanText = s
End Function

Private Function Flat(ByVal s As String) As String
    Flat = Replace(Replace(CleanText(s), vbLf, " "), vbTab, " ")
End Function

Private Function OneLine(ByVal s As String, ByVal limit As Long) As String
    s = Trim$(Flat(s))
    If Len(s) > limit Then s = Left$(s, limit) & "..."
    OneLine = s
End Function
"""

OUTLINE_VBA = """Option Explicit

Function PiMain() As String
    Dim p As Paragraph, n As Long, level As Long, found As Long, s As String, title As String
    s = "paragraph" & vbTab & "level" & vbTab & "page" & vbTab & "text" & vbLf
    For Each p In ActiveDocument.Paragraphs
        n = n + 1
        level = p.OutlineLevel
        If level <= {max_level} Then
            title = OneLine(p.Range.Text, 200)
            If Len(title) > 0 Then
                found = found + 1
                s = s & n & vbTab & level & vbTab & p.Range.Information(1) & vbTab & title & vbLf
            End If
        End If
        If Not PiTimeLeft() Then
            PiMain = s & "(out of time: stopped at paragraph " & n & " of " & ActiveDocument.Paragraphs.Count & ")"
            Exit Function
        End If
    Next p
    PiMain = s & "(" & found & " headings in " & n & " paragraphs)"
End Function
""" + TEXT_HELPERS

READ_PARAGRAPHS_VBA = """Option Explicit

Function PiMain() As String
    Dim doc As Document, first As Paragraph, p As Paragraph, r As Range, total As Long, last As Long, limit As Long
    Set doc = ActiveDocument
    total = doc.Paragraphs.Count
    If {start} > total Then Err.Raise 5, , "start_paragraph {start} is past the last paragraph (" & total & ")"
    Set first = doc.Paragraphs({start})
    last = {end}
    If last = 0 Then
        limit = first.OutlineLevel
        If limit = 10 Then limit = 9
        last = {start}
        Set p = first.Next
        Do Until p Is Nothing
            If p.OutlineLevel <= limit Then Exit Do
            last = last + 1
            Set p = p.Next
        Loop
        If p Is Nothing Then
            Set r = doc.Range(first.Range.Start, doc.Content.End)
        Else
            Set r = doc.Range(first.Range.Start, p.Range.Start)
        End If
    Else
        If last > total Then last = total
        Set r = doc.Range(first.Range.Start, doc.Paragraphs(last).Range.End)
    End If
    PiMain = "paragraphs {start}-" & last & " of " & total & ", pages " & doc.Range(r.Start, r.Start).Information(1) _
        & "-" & r.Information(1) & vbLf & CleanText(r.Text)
End Function
""" + TEXT_HELPERS

READ_PAGES_VBA = """Option Explicit

Function PiMain() As String
    Dim doc As Document, r As Range, pages As Long, last As Long, startPos As Long, endPos As Long
    Set doc = ActiveDocument
    pages = doc.ComputeStatistics(2)
    If {start} > pages Then Err.Raise 5, , "start_page {start} is past the last page (" & pages & ")"
    last = {end}
    If last > pages Then last = pages
    startPos = doc.GoTo(What:=1, Which:=1, Count:={start}).Start
    If last < pages Then
        endPos = doc.GoTo(What:=1, Which:=1, Count:=last + 1).Start
    Else
        endPos = doc.Content.End
    End If
    Set r = doc.Range(startPos, endPos)
    PiMain = "pages {start}-" & last & " of " & pages & ", paragraphs " & doc.Range(0, startPos + 1).Paragraphs.Count _
        & "-" & doc.Range(0, endPos).Paragraphs.Count & vbLf & CleanText(r.Text)
End Function
""" + TEXT_HELPERS

# Paragraph numbers grow from the previous match and the heading search stops at the previous match, so a long
# document is walked about once however many matches there are.
FIND_VBA = """Option Explicit

Function PiMain() As String
    Dim doc As Document, r As Range, h As Paragraph, what As String, s As String, heading As String
    Dim found As Long, index As Long, lastPos As Long, prevStart As Long, before As Long, after As Long
    Set doc = ActiveDocument
{what}
    s = "paragraph" & vbTab & "page" & vbTab & "heading" & vbTab & "context ([[match]])" & vbLf
    index = 1
    prevStart = -1
    Set r = doc.Content
    With r.Find
        .ClearFormatting
        .Text = what
        .Forward = True
        .Wrap = 0
        .Format = False
        .MatchCase = {match_case}
        .MatchWholeWord = {whole_word}
        .MatchWildcards = {wildcards}
        Do While .Execute
            If r.End <= r.Start Then Exit Do
            found = found + 1
            If found <= {max_results} Then
                index = index + doc.Range(lastPos, r.Start + 1).Paragraphs.Count - 1
                lastPos = r.Start
                Set h = r.Paragraphs(1)
                Do Until h Is Nothing
                    If h.Range.End <= prevStart Then Exit Do
                    If h.OutlineLevel < 10 Then
                        heading = OneLine(h.Range.Text, 60)
                        Exit Do
                    End If
                    Set h = h.Previous
                Loop
                If h Is Nothing Then heading = ""
                prevStart = r.Start
                before = r.Start - {context}
                If before < 0 Then before = 0
                after = r.End + {context}
                If after > doc.Content.End Then after = doc.Content.End
                s = s & index & vbTab & r.Information(1) & vbTab & heading & vbTab & Flat(doc.Range(before, r.Start).Text) _
                    & "[[" & Flat(r.Text) & "]]" & Flat(doc.Range(r.End, after).Text) & vbLf
            End If
            If Not PiTimeLeft() Then
                PiMain = s & "(out of time: counted " & found & " matches up to paragraph " & index & ")"
                Exit Function
            End If
            r.Collapse 0
        Loop
    End With
    PiMain = s & "(" & found & " matches" & IIf(found > {max_results}, ", first {max_results} shown", "") & ")"
End Function
""" + TEXT_HELPERS

# ASK and FILLIN fields open a prompt on update and would freeze Word; TOC fields are updated as tables of contents.
UPDATE_FIELDS_VBA = """Option Explicit

Function PiMain() As String
    Dim story As Range, r As Range, f As Field, toc As TableOfContents, tof As TableOfFigures
    Dim updated As Long, prompts As Long, s As String
    For Each story In ActiveDocument.StoryRanges
        Set r = story
        Do Until r Is Nothing
            For Each f In r.Fields
                Select Case f.Type
                    Case 38, 39
                        prompts = prompts + 1
                    Case 13
                    Case Else
                        If f.Update Then
                            updated = updated + 1
                        Else
                            s = s & "failed: " & OneLine(f.Code.Text, 100) & vbLf
                        End If
                End Select
            Next f
            Set r = r.NextStoryRange
        Loop
    Next story
    For Each toc In ActiveDocument.TablesOfContents
        toc.Update
    Next toc
    For Each tof In ActiveDocument.TablesOfFigures
        tof.Update
    Next tof
    PiMain = s & updated & " fields updated, " & ActiveDocument.TablesOfContents.Count & " tables of contents, " _
        & ActiveDocument.TablesOfFigures.Count & " tables of figures" _
        & IIf(prompts > 0, ", skipped " & prompts & " ASK/FILLIN fields (they open a prompt)", "")
End Function
""" + TEXT_HELPERS
FIXED_TIMEOUT = 300  # seconds for the built-in VBA tools; pagination of a long hidden document takes a while


def outline_code(max_level):
    if not 1 <= max_level <= 9:
        raise ValueError("max_level은 1~9입니다")
    return OUTLINE_VBA.format(max_level=max_level)


def read_text_code(start_paragraph, end_paragraph, start_page, end_page):
    if (start_paragraph is None) == (start_page is None):
        raise ValueError("start_paragraph와 start_page 중 하나만 지정하세요")
    if start_paragraph is not None:
        if end_page is not None:
            raise ValueError("end_page는 start_page와 함께 씁니다")
        if start_paragraph < 1 or (end_paragraph is not None and end_paragraph < start_paragraph):
            raise ValueError("문단 번호는 1부터이고 end_paragraph는 start_paragraph 이상이어야 합니다")
        return READ_PARAGRAPHS_VBA.format(start=start_paragraph, end=end_paragraph or 0)
    if end_paragraph is not None:
        raise ValueError("end_paragraph는 start_paragraph와 함께 씁니다")
    end_page = start_page if end_page is None else end_page
    if start_page < 1 or end_page < start_page:
        raise ValueError("쪽 번호는 1부터이고 end_page는 start_page 이상이어야 합니다")
    return READ_PAGES_VBA.format(start=start_page, end=end_page)


def find_code(text, match_case, whole_word, wildcards, max_results, context):
    if not text or len(text) > 255:
        raise ValueError("text는 1~255자여야 합니다(Word 찾기 제한)")
    flag = {True: "True", False: "False"}
    return FIND_VBA.format(what=vba_text("what", text), match_case=flag[match_case], whole_word=flag[whole_word],
                           wildcards=flag[wildcards], max_results=max(1, min(max_results, 500)),
                           context=max(0, min(context, 200)))


def _close_opened():
    """On disconnect: close what open_document opened, discarding changes, and quit the hidden Word it started."""
    global _own_word
    import pywintypes
    import win32com.client
    apps = [_own_word] if _own_word is not None else []
    try:
        apps.append(win32com.client.GetActiveObject("Word.Application"))
    except pywintypes.com_error:
        pass
    for app in apps:
        try:
            for doc in _documents(app):
                if doc.FullName.casefold() in _opened:
                    doc.Close(0)  # wdDoNotSaveChanges
        except pywintypes.com_error:  # that Word is gone or busy; nothing more to do
            pass
    _opened.clear()
    if _own_word is not None:
        try:
            if _own_word.Documents.Count == 0:
                _own_word.Quit(0)
        except pywintypes.com_error:
            pass
        _own_word = None


def close_opened_on_exit():
    """Run the cleanup on the COM thread after any running call; exit anyway if Word stays stuck."""
    import sys
    try:
        _executor.submit(_close_opened).result(timeout=CLEANUP_TIMEOUT)
    except Exception as error:  # stuck on a dialog or a long VBA run: do not hang the process
        print(f"word_vba: 숨겨 연 문서를 닫지 못했습니다: {type(error).__name__} {error}", file=sys.stderr)
        sys.stderr.flush()
        os._exit(0)


def _compile_error_line(app, module_name):
    """Word selects the offending line in the VBA editor after a compile error; read it when it can be read."""
    try:
        pane = app.VBE.ActiveCodePane
        if pane is None or pane.CodeModule.Parent.Name != module_name:
            return None
        selection = pane.GetSelection(0, 0, 0, 0)
        return int(selection[0]) if selection and selection[0] else None
    except Exception:  # VBE access varies by Word version; the line is a bonus
        return None


def com_detail(error):
    """Word's own message when there is one, else the COM message, with the HRESULT for anything unexplained."""
    excepinfo = getattr(error, "excepinfo", None)
    if excepinfo and excepinfo[2]:
        return str(excepinfo[2]).strip()
    message = str(getattr(error, "strerror", "") or error).strip()
    return f"{message} (HRESULT {getattr(error, 'hresult', '?')})"


def describe(error):
    import pywintypes
    if isinstance(error, ValueError):
        return str(error)
    if isinstance(error, pywintypes.com_error):
        return f"Word COM 오류: {com_detail(error)}"
    return f"예상하지 못한 오류 {type(error).__name__}: {error}"


TIMEOUT_HELP = ("VBA가 {timeout}초 안에 끝나지 않았습니다. Word에 VBA 컴파일 오류나 확인 창이 떠 있으면 닫으세요. "
                "창이 없다면 코드가 아직 도는 중이며 끝나야 다음 호출을 받습니다. 다음 코드는 긴 반복에서 "
                "PiTimeLeft()를 확인해 중간 결과와 이어서 할 위치를 돌려주게 하세요. 이 실행이 실패로 끝나면 "
                "그 이유는 다음 호출 결과의 previous_run에 나옵니다")
OPEN_TIMEOUT_HELP = ("Word가 {timeout}초 안에 문서를 열지 못했습니다. 숨긴 Word에 창이 떠 있을 수 있습니다. "
                     "작업 관리자에서 WINWORD.EXE를 끝내야 할 수 있으니 사용자에게 알리세요")


async def _call(function, *args, timeout=None, timeout_help=TIMEOUT_HELP):
    global _busy, _late_error
    if _busy:
        raise ToolError("이전 VBA 실행이 아직 끝나지 않았습니다. Word에 오류·확인 창이 떠 있으면 닫은 뒤 다시 시도하세요")
    previous, _late_error = _late_error, None
    _busy = True
    timed_out = False
    future = asyncio.get_running_loop().run_in_executor(_executor, function, *args)

    def done(finished):
        global _busy, _late_error
        _busy = False
        if timed_out and not finished.cancelled() and finished.exception() is not None:
            _late_error = describe(finished.exception())
    future.add_done_callback(done)
    # MCP SDK 2 shows the model the text of a ToolError only
    try:
        result = await asyncio.wait_for(asyncio.shield(future), timeout)
    except asyncio.TimeoutError:
        timed_out = True
        raise ToolError(timeout_help.format(timeout=timeout)) from None
    except Exception as error:
        prefix = f"[직전 시간 초과 실행의 결과] {previous}\n" if previous else ""
        raise ToolError(prefix + describe(error)) from None
    if previous and isinstance(result, dict):
        result = {"previous_run": previous, **result}
    return result


def create_server():
    server = MCPServer("Word VBA", version="1.3.0")

    @server.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
    async def list_documents() -> dict[str, Any]:
        """List documents open in Word: name, full path, which one is active, which ones are hidden."""
        return await _call(_list_documents, timeout=30)

    @server.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
    async def open_document(path: str, read_only: bool = True) -> dict[str, Any]:
        """Open a Word file silently: hidden window, no dialogs, auto macros off, not added to recent files.

        Starts a hidden Word when none is running. Password-protected files fail instead of asking.
        Use the returned name as `document` in run_vba; close it with close_document when done.
        When the MCP connection ends, documents opened here are closed without saving.
        """
        return await _call(_open_document, path, read_only, timeout=120, timeout_help=OPEN_TIMEOUT_HELP)

    @server.tool(annotations={"readOnlyHint": False, "destructiveHint": True})
    async def close_document(document: str, save: bool | None = None) -> dict[str, Any]:
        """Close a document open in Word (name or full path). With unsaved changes, save=true saves first,
        save=false discards them; omitted, it refuses. Quits the hidden Word open_document started once it is empty.
        """
        return await _call(_close_document, document, save, timeout=60)

    @server.tool(annotations={"readOnlyHint": False, "destructiveHint": True})
    async def run_vba(code: str, document: str | None = None, undo_name: str = "MCP: VBA",
                      timeout_seconds: int = 120, max_chars: int = DEFAULT_OUTPUT) -> dict[str, Any]:
        """Run a VBA module against a document open in Word and return what PiMain returns.

        code must define `Function PiMain() As String`; helper Subs/Functions may follow. The target document
        (document name/path, or the active one) is ActiveDocument while it runs. Build output with vbLf.
        This is VBA, not VB.NET: return with `PiMain = s` (no Return), Dim then assign on the next line, x = x + 1,
        Set for objects, Is Nothing, <> and And/Or, ' comments, "" inside strings, On Error GoTo instead of Try.
        Return only what the task needs (counts, matching lines, one section), not whole documents.
        Output over max_chars (default 8000) is cut; the rest is kept for read_output.
        Long loops: `If Not PiTimeLeft() Then` stop and return the partial result plus where to resume.
        MsgBox/InputBox show nothing; their text comes back in messages. Unclosed blocks and open strings are
        reported with line numbers before Word sees the code; a compile error comes back with Word's message;
        runtime errors come back as 'VBA 실행 오류 <number>: <description>'. All changes are one Ctrl+Z entry named undo_name.
        Word facts: Range.Information(1) = printed page number (what a TOC shows), Information(3) = page counted
        from the first page; Information forces page layout, so call it for headings, not every paragraph.
        TOC entries are Hyperlinks whose SubAddress is a hidden _Toc bookmark (Bookmarks.ShowHidden = True) on the
        heading; Paragraph.OutlineLevel 1-9 = heading level, 10 = body text; Fields(i).Code / .Result.
        Loop with For Each over collections; Paragraphs(i) by index is slow on long documents.
        For headings, reading, searching and field updates use get_outline, read_text, find_text, update_fields.
        """
        timeout = max(5, min(timeout_seconds, 580))
        return await _call(_run_vba, code, document, undo_name, timeout, max(500, min(max_chars, MAX_OUTPUT)),
                           timeout=timeout)

    @server.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
    async def document_info(document: str | None = None) -> dict[str, Any]:
        """Counts and state of a document (default: the active one): pages, words, paragraphs, sections, tables,
        fields, tables of contents, comments, revisions, track changes, shapes, protection, read-only, saved."""
        return await _call(_document_info, document, timeout=120)

    @server.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
    async def get_outline(document: str | None = None, max_level: int = 9) -> dict[str, Any]:
        """Headings (OutlineLevel 1..max_level) as tab-separated lines: paragraph number, level, printed page
        number (what a TOC shows), text. Pass a paragraph number to read_text to read that section."""
        try:
            code = outline_code(max_level)
        except ValueError as error:
            raise ToolError(str(error)) from None
        return await _call(_run_vba, code, document, "MCP: outline", FIXED_TIMEOUT, DEFAULT_OUTPUT,
                           timeout=FIXED_TIMEOUT)

    @server.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
    async def read_text(document: str | None = None, start_paragraph: int | None = None,
                        end_paragraph: int | None = None, start_page: int | None = None,
                        end_page: int | None = None) -> dict[str, Any]:
        """Read part of a document as text. Give start_paragraph or start_page, not both.

        start_paragraph without end_paragraph reads a heading's whole section (up to the next heading of the same
        or a higher level); for body text, up to the next heading. Pages count from the first physical page
        (not the printed number); end_page defaults to start_page. The first line gives the paragraph and page
        range. Table cells end with a tab. Long text is cut and continues with read_output.
        """
        try:
            code = read_text_code(start_paragraph, end_paragraph, start_page, end_page)
        except ValueError as error:
            raise ToolError(str(error)) from None
        return await _call(_run_vba, code, document, "MCP: read text", FIXED_TIMEOUT, DEFAULT_OUTPUT,
                           timeout=FIXED_TIMEOUT)

    @server.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
    async def find_text(text: str, document: str | None = None, match_case: bool = False, whole_word: bool = False,
                        wildcards: bool = False, max_results: int = 30, context: int = 40) -> dict[str, Any]:
        """Find text in the document body (not headers, footers or footnotes) with Word's Find.

        Returns tab-separated lines: paragraph number, printed page number, nearest heading above, and context
        characters on each side with the match in [[ ]], then the total count. wildcards=true uses Word wildcard
        syntax (?, *, [a-z], {n}, <word>), not regular expressions; ^p is a paragraph mark. Up to 255 characters.
        """
        try:
            code = find_code(text, match_case, whole_word, wildcards, max_results, context)
        except ValueError as error:
            raise ToolError(str(error)) from None
        return await _call(_run_vba, code, document, "MCP: find", FIXED_TIMEOUT, DEFAULT_OUTPUT,
                           timeout=FIXED_TIMEOUT)

    @server.tool(annotations={"readOnlyHint": False, "destructiveHint": False})
    async def update_fields(document: str | None = None) -> dict[str, Any]:
        """Update every field in all parts of the document (body, headers, footers, text boxes), then tables of
        contents and figures with their page numbers. ASK/FILLIN fields are skipped because they open a prompt.
        Does not save; one Ctrl+Z entry undoes it."""
        return await _call(_run_vba, UPDATE_FIELDS_VBA, document, "MCP: update fields", FIXED_TIMEOUT,
                           DEFAULT_OUTPUT, timeout=FIXED_TIMEOUT)

    @server.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
    async def read_output(output_id: str, offset: int, max_chars: int = DEFAULT_OUTPUT) -> dict[str, Any]:
        """Read more of a long run_vba output (output_id and next_offset from run_vba). Kept in memory, last 5 only."""
        try:
            return read_stored_output(output_id, max(0, offset), max(500, min(max_chars, MAX_OUTPUT)))
        except ValueError as error:
            raise ToolError(str(error)) from None

    return server


if __name__ == "__main__":
    try:
        create_server().run(transport="stdio")
    finally:
        close_opened_on_exit()
