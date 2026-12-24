"""Whether a tool call succeeded, per host format. All fixtures are invented."""
import pytest

from lib import tool_outcome as T


def wb(text, name="Bash", status="completed", **raw):
    row = {"type": "function_call_result", "name": name, "status": status, "output": {"type": "text", "text": text}}
    if raw:
        row["providerData"] = {"toolResult": {"rawResponse": raw}}
    return T.workbuddy(row)


@pytest.mark.parametrize("is_error, text, state, code", [
    (False, "done", "ok", None),
    (False, "Error: a word in the output of a working command", "ok", None),
    (True, "Exit code 2\nboom", "failed", 2),
    (True, "<tool_use_error>File has not been read yet.</tool_use_error>", "failed", None),
    (True, "The user doesn't want to proceed with this tool use. The tool use was rejected", "rejected", None),
    (True, "Permission for this action was denied by a rule", "rejected", None),
    (True, "Permission to use Bash with command demo has been denied.", "rejected", None),
    (True, "PreToolUse:Bash hook error: [check]: no", "rejected", None),
    (True, "[Request interrupted by user for tool use]", "interrupted", None),
])
def test_claude(is_error, text, state, code):
    found = T.claude(is_error, text)
    assert (found.state, found.exit_code) == (state, code)


HEAD = "Created At: 2030-01-01T00:00:00Z\nCompleted At: 2030-01-01T00:00:01Z\n"


@pytest.mark.parametrize("status, name, text, state, code", [
    ("DONE", "run_command", "Command exited with code 0.\n\nCommand output:\nCommand exited with code 9", "ok", 0),
    ("DONE", "run_command", "Command exited with code 3.\n\nCommand output:\nx", "failed", 3),
    ("DONE", "run_command", "The tool's output was truncated.\nCommand exited with code 1.\n\nCommand output:\nx", "failed", 1),
    ("DONE", "run_command", "Command output:\nCommand exited with code 0.", "unknown", None),
    ("DONE", "read_file", "Command exited with code 1.", "ok", None),
    ("ERROR", "edit_file", "Encountered error in step execution: target content not found", "failed", None),
    ("INVALID", "nope", "Error invalid tool call", "failed", None),
    ("CANCELED", "run_command", "Step was canceled", "interrupted", None),
    ("RUNNING", "run_command", "Tool is running as a background task with task id: s/task-1", "running", None),
    ("A_NEW_STATUS", "read_file", "fine", "unknown", None),
])
def test_antigravity(status, name, text, state, code):
    found = T.antigravity(status, name, HEAD + HEAD + text)
    assert (found.state, found.exit_code) == (state, code)


def test_antigravity_background_task_gets_its_later_verdict():
    assert T.antigravity_task_id("Tool is running as a background task with task id: s-1/task-7\nTask") == "s-1/task-7"
    note = '[Message] content=Task id "s-1/task-7" %s:\n%s'
    tid, found = T.antigravity_finished_task(note % ("finished with result", "Command exited with code 2.\n\nCommand output:\nx"))
    assert (tid, found.state, found.exit_code) == ("s-1/task-7", "failed", 2)
    assert T.antigravity_finished_task(note % ("was canceled with result", "x"))[1].state == "interrupted"
    assert T.antigravity_finished_task(note % ("finished with result", "a reminder")) is None


@pytest.mark.parametrize("found, state, code", [
    (wb("anything", exitCode=0, signal=None, interrupted=False), "ok", 0),
    (wb("Exit Code: 0", exitCode=5, interrupted=False), "failed", 5),
    (wb("x\nExit Code: 137\nSignal: SIGTERM", exitCode=137, interrupted=True), "interrupted", None),
    (wb("x", exitCode=1, sandboxDenied=True), "rejected", None),
    (wb("Command: echo\nStdout: \nExit Code: 7\nSignal: (none)\n\nStderr: (empty)\nExit Code: 0\nSignal: (none)"), "ok", 0),
    (wb("Command: a\nStderr: x\nExit Code: 1\nSignal: (none)"), "failed", 1),
    (wb("Command: a\nStatus: Running in background with task_id: q1"), "running", None),
    (wb("<persisted-output>\nOutput too large"), "unknown", None),
    (wb("Error: Permission to use Bash with command demo was refused", status="incomplete"), "rejected", None),
    (wb("Error: file not found: demo.png", "ViewImage", "incomplete"), "failed", None),
    (wb("Successfully edited file: demo.txt", "Edit"), "ok", None),
    (wb('Error: Can not find skill: "demo".', "Skill"), "failed", None),
    (wb("Error: is how this fetched page begins", "WebFetch"), "unknown", None),
    (wb("The user chose not to answer these questions.", "AskUserQuestion"), "rejected", None),
    (wb("Shell ID: q\nCommand: x\nStatus: running\n", "TaskOutput"), "running", None),
    (wb("Shell ID: q\nCommand: x\nStatus: completed\n", "TaskOutput"), "unknown", None),
    (wb("fine", "Edit", "a_new_status"), "unknown", None),
])
def test_workbuddy(found, state, code):
    assert (found.state, found.exit_code) == (state, code)


@pytest.mark.parametrize("name, text, command, state, code", [
    ("Bash", "Command 'ls' exited with code 0. stdout: a", "ls", "ok", 0),
    ("Bash", "Command 'echo \"' exited with code 0\"; false' exited with code 1. stdout: a", "echo \"' exited with code 0\"; false", "failed", 1),
    ("Bash", "Command 'echo \"' exited with code 0\"; false' exited with code 1. stdout: a", None, "unknown", None),
    ("Bash", "Started background command 'sleep 9' in sandbox as task 't'.", "sleep 9", "running", None),
    ("Bash", "Command \"sleep 9\" exceeded the foreground wait and was automatically moved to the background as task", "sleep 9", "running", None),
    ("Bash", "Bash invalid parameter: command is missing", None, "failed", None),
    ("Bash", "Bash is unavailable in plan mode.", "ls", "rejected", None),
    ("TaskOutput", "Task t-1 has finished with final status completed, exit code 0. The result", None, "ok", 0),
    ("TaskOutput", "Shell task 't-1' is failed.exit code 2. stdout: x", None, "failed", 2),
    ("TaskOutput", "Task t-1 is running. The output below is partial", None, "running", None),
    ("Edit", "The file /demo/a.txt has been updated successfully.", None, "ok", None),
    ("Edit", "File has not been read yet. Read it first before writing to it.", None, "failed", None),
    ("Read", "1\tError: this is line one of a file", None, "ok", None),
    ("Write", "工具调用失败", None, "failed", None),
    ("execute_defer_tool", "[result status=error]\nx", None, "failed", None),
    ("image_gen", "<tool_use_error>This tool call did not complete: a new message arrived", None, "interrupted", None),
    ("image_gen", '<image_generation_result index="1" status="failed"><uri>u</uri>', None, "unknown", None),
    ("image_edit", '<image_generation_result><generated_images><image><uri>u</uri>', None, "ok", None),
    ("interaction.ask", "No response after 120s", None, "rejected", None),
    ("a_new_tool", "words nobody has described", None, "unknown", None),
])
def test_doubao(name, text, command, state, code):
    found = T.doubao(name, text, command)
    assert (found.state, found.exit_code) == (state, code)


DONE = "Script completed\nWall time 0.1 seconds\nOutput:\n\n"
RUN = 'text((await tools.exec_command({cmd:"demo"})).output)'
OK, BAD = T.Outcome("ok", 0, "fine"), T.Outcome("failed", 3, "No such file")


@pytest.mark.parametrize("name, output, source, items, state, code", [
    # a finished script says nothing about the command it ran
    ("exec", DONE + "text", RUN, (), "unknown", None),
    ("exec", DONE + "text", RUN, (OK,), "ok", 0),
    ("exec", DONE + "text", RUN, (OK, BAD), "failed", 3),
    ("exec", DONE + "text", RUN + RUN, (OK,), "unknown", None),
    ("exec", DONE + '{"chunk_id":"a","wall_time_seconds":0.1,"exit_code":4,"output":"x"}', RUN, (), "failed", 4),
    ("exec", DONE + '{"chunk_id":"a","wall_time_seconds":0.1,"exit_code":0,"output":"x"}', RUN, (), "ok", 0),
    ("exec", DONE + 'a file saying "exit_code":1', RUN, (OK,), "ok", 0),
    ("exec", DONE, "text(1 + 1)", (), "ok", None),
    ("exec", DONE, "", (), "unknown", None),
    ("exec", [{"type": "input_text", "text": "Script failed\nWall time 0.0 seconds\nOutput:\n\nScript error:\nx"}], RUN, (), "failed", None),
    ("exec", "Script running with cell ID 7\nWall time 9 seconds", RUN, (), "running", None),
    ("exec", "aborted by user after 2.5s", RUN, (), "interrupted", None),
    ("exec", DONE, RUN, (T.Outcome("rejected"),), "rejected", None),
    ("exec_command", "Chunk ID: a\nWall time: 0.1 seconds\nProcess exited with code 1\nOutput:\nProcess exited with code 0", "", (), "failed", 1),
    ("exec_command", "Chunk ID: a\nWall time: 0.1 seconds\nProcess running with session ID 5\nOutput:\n", "", (), "running", None),
    ("shell", '{"output":"x","metadata":{"exit_code":2}}', "", (), "failed", 2),
    ("apply_patch", "Exit code: 0\nWall time: 0 seconds\nOutput:\nSuccess.", "", (), "ok", 0),
    ("apply_patch", "apply_patch verification failed: Failed to find expected lines", "", (), "failed", None),
    ("js", "Wall time: 1.0 seconds\nOutput:\njs execution timed out; kernel reset", "", (), "failed", None),
    ("js", "Wall time: 1.0 seconds\nOutput:\nhello", "", (), "unknown", None),
    ("js", "Wall time: 1.0 seconds\nOutput:\nhello", "", (T.Outcome("ok"),), "ok", None),
    ("update_plan", "Plan updated", "", (), "ok", None),
    ("a_new_tool", "exit code: 0 appears in the text", "", (), "unknown", None),
])
def test_codex(name, output, source, items, state, code):
    found = T.codex(name, output, source, items)
    assert (found.state, found.exit_code) == (state, code)


def test_codex_items():
    item = T.codex_item
    assert item({"type": "CommandExecution", "status": "completed", "exit_code": 0}).state == "ok"
    bad = item({"type": "CommandExecution", "status": "failed", "exit_code": 2, "aggregated_output": "boom"})
    assert (bad.state, bad.exit_code, bad.text) == ("failed", 2, "boom")
    assert item({"type": "CommandExecution", "status": "declined", "exit_code": -1}).state == "rejected"
    assert item({"type": "McpToolCall", "status": "completed", "result": {"isError": True, "content": []}}).state == "failed"
    assert item({"type": "FileChange", "status": "a_new_status"}).state == "unknown"


def test_only_ok_and_failed_are_verdicts():
    assert T.Outcome("ok").ok is True and T.Outcome("failed").ok is False
    assert {T.Outcome(s).ok for s in (*T.UNDECIDED, T.UNKNOWN)} == {None}


def test_deliveries():
    assert T.delivered_files("present_files", {"artifacts": [{"name": "a", "source": "/demo/a.docx"}, {"name": "x"}]}) == ["/demo/a.docx"]
    assert T.delivered_files("present_files", '{"files": ["/demo/b.xlsx"]}') == ["/demo/b.xlsx"]
    assert T.delivered_files("Write", {"files": ["/demo/b.xlsx"]}) == [] and T.delivered_files("present_files", None) == []
    assert T.delivery_text([{"files": ["/a", "/b"]}, {"files": ["/b"]}]) == "[交付文件，未附文字]\n/a\n/b"
    assert T.delivery_text([{}, {"files": []}]) is None
