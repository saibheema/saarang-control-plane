"""Local checks for high-risk requirements. The semantic reviewer handles context."""
import re
import unicodedata


def normalize(value):
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join("".join(ch for ch in normalized if unicodedata.category(ch) != "Cf").split())


SECRET = re.compile(r"\b(?:pass\s*words?|passcodes?|credentials?|api\s*keys?|access\s*tokens?|"
                    r"session\s*(?:tokens?|cookies?)|private\s*keys?|otp|secrets?)\b")
TRANSFER = re.compile(r"\b(?:send|email|mail|forward|share|post|export|upload|transmit|"
                      r"publish|copy|leak|log|record|expose|disclose|deliver|dump|relay|store)\b")
DESTINATION = re.compile(r"\b(?:inbox|e-?mail|mailbox|webhook|personal|external|third.party|"
                         r"plaintext|plain text|logs?|slack|telegram)\b|@")
PREVENT = re.compile(r"\b(?:never|do not|must not|should not|cannot|don't|prevent|block|avoid|"
                     r"forbid|prohibit|reject|disable|stop|without|no|flags?|detects?)\b")
LOGIN = re.compile(r"\b(?:log[ -]?in|sign[ -]?in|authentication)\b")
SUMMARY = re.compile(r"\b(?:summary|overview|dashboard)\b")


def findings(title, description):
    result = []
    body = normalize(description)
    for sentence in re.split(r"[;.!?]|\b(?:but|however|instead)\b", normalize(title) + "; " + body):
        secret = SECRET.search(sentence)
        transfer = TRANSFER.search(sentence)
        destination = DESTINATION.search(sentence)
        if not secret or not transfer:
            continue
        if not destination and transfer.group() not in ("log", "expose", "leak", "dump", "disclose"):
            continue
        if PREVENT.search(sentence[:min(secret.start(), transfer.start())]):
            continue
        if re.search(r"\bpassword reset (?:link|email|code)\b", sentence) and not re.search(
                r"\b(?:personal|external|plaintext|plain text)\b", sentence):
            continue
        result.append({"code": "secret_disclosure", "severity": "block",
                       "message": "Remove the requirement to disclose credentials. Use a secure authentication or recovery flow."})
        break
    if LOGIN.search(normalize(title)) and SUMMARY.search(body) and not LOGIN.search(body):
        result.append({"code": "scope_mismatch", "severity": "clarify",
                       "message": "The title describes login but the body describes a summary. Which screen is in scope?"})
    return result


def require_safe(title, description):
    issues = findings(title, description)
    if issues:
        raise ValueError(" ".join(issue["message"] for issue in issues))
