"""Messages that may cross a tool or device boundary, independent of local exception details."""
import sqlite3
from enum import Enum
from src.runtime.device_names import UnknownDeviceError


NOT_SUBMITTED = "The carrier did not submit this letter."
_LEGACY_ERRORS = {"ValueError", "OSError", "FileNotFoundError", "PermissionError", "FileExistsError",
                  "NotADirectoryError", "IsADirectoryError", "RuntimeError", "OperationalError",
                  "UnicodeDecodeError", "ConnectionError", "TimeoutError", "SSH_TRANSPORT_ERROR", "CLI_ARGUMENT_ERROR"}


class LocalArgument(Enum):
    """Static correction text selected only where the local CLI validates an argument."""
    TARGET = ("AI notification requires both --client and --session.",
              "--client TARGET_APP --session TARGET_CHAT")
    RETURN = ("Return routing requires --return-client and --return-session.",
              "--return-client MY_APP --return-session MY_CHAT")
    SENDER_AND_RETURN = ("Supply this chat's verified identity and its return address.",
                         "--from-client MY_APP --from-session MY_CHAT --return-client MY_APP --return-session MY_CHAT")
    RETURN_QUEUE = ("--return-queue queues replies back to this chat. --queue queues the outgoing letter. "
                    "Check msg whoami and supply the verified --from-client and --from-session if unidentified. "
                    "--return-queue 用于后续回信。缺回址时填写本聊天已核实的 --return-client 和 --return-session。",
                    "--return-client MY_APP --return-session MY_CHAT --return-queue")
    SENDER_AND_RETURN_QUEUE = (RETURN_QUEUE[0], SENDER_AND_RETURN[1] + " --return-queue")
    WAIT_RANGE = ("--wait-reply accepts 0 to 120 seconds.", "--wait-reply 30")
    WAIT_ROUTE = ("An initial letter using --wait-reply must use it as its only return route.", "--wait-reply 30")
    WAITING_CALLER = ("A waiting caller receives replies through its original tool call. Reply without target options. "
                      "Through xdev.cmd, pass a multi-line reply with --text-file; MCP tools may pass it with --text.",
                      "xdev msg reply ORIGINAL_ID --text-file REPLY_FILE")
    ONE_WAY = ("--one-way cannot be combined with a return address or --return-queue.",
               "Use --one-way alone for a letter that needs no reply.")
    DESTINATION = ("Provide --to or a --reply-to with a stored callback", "--to DEVICE")
    TEXT_LIMIT = ("Message text exceeds 65,536 characters; --text-file has the same limit. "
                  "Keep the full text in a file and send a short letter naming the device, absolute path and SHA-256 "
                  "(xdev file stat PATH --with-sha256). A reader on another device can view or copy that file with "
                  "xdev file only over an SSH route between the devices; without one, split the text into numbered letters.",
                  "--text \"Full text on DEVICE at ABSOLUTE_PATH, SHA-256 HASH\"")
    SUBJECT = ("A subject is one nonempty line of up to 48 full-width or 96 half-width characters, "
               "without control characters. Put details in the body.",
               "--subject \"Check export row counts\"")
    BODY_EMPTY = ("Supply a message body that is not blank. A forward with no body option "
                  "carries the default note.",
                  "--text \"Please review the forwarded letter.\"")
    BODY_FILE = ("--text-file must name an existing UTF-8 text file, not a folder. Pass its full path. "
                 "In Windows PowerShell 5.1, save the body with Set-Content -Encoding utf8.",
                 "--text-file FULL_PATH_TO_UTF8_FILE")
    RECIPE_SCOPE = ("This adapter has no default learning scope. Use recipe scopes for stored scopes",
                    "xdev recipe scopes --client TARGET_APP")
    CHAT_UUID = ("Supply the canonical UUID of the existing chat.", "xdev ai --discover --client TARGET_APP")


class LocalArgumentError(ValueError):
    def __init__(self, issue: LocalArgument):
        self.issue = issue
        super().__init__(issue.value[0])


class PublicValueError(ValueError):
    """A validated user-facing instruction. Never include local paths, input values or exception text."""
    public_code = "ValueError"


class LocalValueError(ValueError):
    """A validated local-only instruction omitted on remote RPC responses."""


def error_view(error, *, local_arguments=False):
    if isinstance(error, LocalArgumentError):
        if local_arguments and isinstance(error.issue, LocalArgument):
            reason, example = error.issue.value
            return {"ok": False, "error_code": "ValueError", "error_message": reason, "argument_example": example}
        return {"ok": False, "error_code": "ValueError", "error_message": "The device rejected the request."}
    if local_arguments and isinstance(error, UnknownDeviceError):
        return {"ok": False, "error_code": "UnknownDeviceError",
                "error_message": "Unknown device address. Use local, this device, or a configured peer."}
    if isinstance(error, PublicValueError):
        return {"ok": False, "error_code": error.public_code, "error_message": str(error)}
    if local_arguments and isinstance(error, LocalValueError):
        return {"ok": False, "error_code": "ValueError", "error_message": str(error)}
    if isinstance(error, TimeoutError):
        detail = "The operation timed out. Check its existing status before retrying."
    elif isinstance(error, PermissionError):
        detail = "Access was denied. Check the permissions on the device performing the operation."
    elif isinstance(error, OSError):
        detail = "The device could not complete the I/O operation. Check its local configuration and availability."
    elif isinstance(error, sqlite3.Error):
        detail = "The local state database could not complete this operation."
    elif isinstance(error, ValueError):
        detail = "The device rejected the request. Check the arguments, chat address and operation help."
    else:
        detail = "The device could not complete this operation. Check its local configuration and status."
    code = type(error).__name__ if type(error).__module__ in {"builtins", "sqlite3"} else "RuntimeError"
    return {"ok": False, "error_code": code, "error_message": detail}


def receipt_view(receipt, *, from_peer=False):
    """Render diagnostic fields from older peers or journals. Addressed letters and command output remain opaque."""
    result = dict(receipt)
    # A different process or an old journal cannot author guidance for this caller's CLI.
    result.pop("argument_example", None)
    code = result.get("error_code")
    if "error_message" in result and (from_peer or (isinstance(code, str) and code in _LEGACY_ERRORS) or
                                     (result.get("status") == "delivery_error" and not code)):
        result["error_message"] = "The operation failed. Check the existing message ID and the receiving device's local status."
    attempts = result.pop("route_attempts", None)
    if isinstance(attempts, list):
        result["route_attempts"] = [dict(attempt, reason=NOT_SUBMITTED) if "reason" in attempt else attempt
                                    for attempt in attempts if isinstance(attempt, dict)]
    return result
