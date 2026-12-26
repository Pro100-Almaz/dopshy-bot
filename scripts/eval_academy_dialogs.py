"""Replay eval for the academy bots: greet once, re-greet after 24h, answer FAQs.

Runs the REAL pipeline (router, LLM, RAG, trial flow; OpenAI key from .env)
against a LOCAL Postgres and a temp SQLite history. Nothing is ever sent to
WhatsApp/YCloud: every send function is replaced with a capture.

Run:
  POSTGRES_DSN=postgresql://dopshy:changeme@localhost:55432/dopshy_test POSTGRES_MAX_CONN=60 \
    PYTHONPATH=. poetry run python scripts/eval_academy_dialogs.py \
    [--evidence PATH] [--judge] [--save OUT.json] [--compare BASELINE.json]

Exit code 1 when a gated suite fails.

Evidence gate, identical consecutive replies: only replies sent OUTSIDE a
signup are gated (== 0) — that is the loop the bot must never fall into.
Inside a signup the flow re-asks its pending step unchanged by design and has
its own stall/handover logic, so those repeats are reported separately
(evidence_identical_in_signup, not gated). Known backlog behind them: the trial
flow does not take a birth year as the age answer and has no intake for
several children (evidence chat11: «Балаңыз неше жаста?» re-asked).
"""
import argparse
import json
import os
import re
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

# ── Safety first, before config is imported ──────────────────────────────────
_DSN = os.environ.get("POSTGRES_DSN", "")
if not re.search(r"@(localhost|127\.0\.0\.1)[:/]", _DSN):
    sys.exit("Refusing to run: POSTGRES_DSN must point at localhost.")
os.environ.setdefault("CONVERSATION_DB_PATH", os.path.join(tempfile.gettempdir(), "academy_eval_conv.db"))
os.environ["BOT_ONLY_NUMBERS"] = ""

import sqlite3  # noqa: E402

import config  # noqa: E402
from handlers import message_handler, whatsapp_client  # noqa: E402
from integrations import client_notify, test_context  # noqa: E402
from integrations.providers.payload import (  # noqa: E402
    IncomingWhatsAppMessage, WhatsAppBusiness, WhatsAppCustomer,
)
from integrations.repo import academy_repo, agent_test_repo, bot_pause_repo  # noqa: E402
from utils import now_almaty  # noqa: E402

CASES = Path(__file__).resolve().parent.parent / "tests" / "eval" / "academy_dialogs.json"
EVIDENCE_BOTS = {"766688233186438": "dopsy_fs_school", "829245460282058": "dopsy_boxing"}

# ── Judges: independent of the implementation's own regexes ──────────────────
GREET_RE = re.compile(r"здравствуй|приветству|добр(ый|ое|ого) (день|вечер|утро|времени)|с[әа]лемет|саламат|ассалау|қайырлы", re.I)
KK_RE = re.compile(r"[әіңғүұқөһӘІҢҒҮҰҚӨҺ]")
HANDOVER_MARKS = ("Передал администратору", "Әкімшіге жеткіздім",
                  *(t.rstrip(".") for t in message_handler._ACADEMY_UNCLEAR_REPLY.values()))
ADDRESS_RE = re.compile(r"С[ыі][гғ]ана[кқ]", re.I)
ERROR_REPLY = "Произошла ошибка"
SMALL_TALK = {"ок", "ok", "спасибо", "рахмет", "жақсы", "жаксы", "хорошо"}


def is_greeting(reply: str) -> bool:
    return bool(GREET_RE.search(reply[:60]))


def is_handover(reply: str) -> bool:
    return any(m in reply for m in HANDOVER_MARKS)


def may_be_silent(text: str) -> bool:
    """Only small talk (ok/thanks/hello) may go unanswered, and only as a repeat."""
    t = re.sub(r"[^\w\s]", "", text.lower()).strip()
    return t in SMALL_TALK or (len(t.split()) <= 2 and bool(GREET_RE.search(t)))


# ── Capture-only senders ─────────────────────────────────────────────────────
def _capture(channel, to, text, *a, **k):
    test_context.capture_reply(to, text)
    return {"messages": [{"id": "eval"}]}


def _noop(*a, **k):
    return None


message_handler.send_text_message = _capture
message_handler._send_text_message = _capture
message_handler.mark_as_read = _noop
message_handler.is_existing_academy_client = lambda phone: False
for _name in dir(whatsapp_client):
    if _name.startswith("send_"):
        setattr(whatsapp_client, _name, _capture)
whatsapp_client.mark_as_read = _noop
client_notify.touch_inbound = _noop


def pid_for(bot_name: str) -> str:
    pid = agent_test_repo.phone_number_id_for(bot_name)
    if not pid:
        sys.exit(f"{bot_name} is not configured (WHATSAPP_PHONE_NUMBER_ID_BOT_* in .env)")
    return pid


_serial = iter(range(1, 10000))


def new_phone() -> str:
    # Digits only, like the agent-test console: rows are stored that way, and
    # purge_test_data matches the phone exactly.
    return f"7{config.CONSOLE_TEST_NATIONAL_PREFIX}{next(_serial):04d}"


def reset(pid: str, phone: str) -> None:
    # Delete the row rather than clear_history: an emptied row still counts as
    # activity, and the first message must look like a first contact.
    with sqlite3.connect(config.CONVERSATION_DB_PATH) as conn:
        conn.execute("DELETE FROM conversations WHERE chat_id = ?", (f"{pid}:{phone}",))
    bot_pause_repo.set_bot_paused(phone, False)
    agent_test_repo.purge_test_data(phone)


def turn(pid: str, phone: str, text: str) -> list[str]:
    payload = IncomingWhatsAppMessage(
        provider="meta", provider_message_id="eval", whatsapp_message_id="eval",
        message_type="text", text=text,
        customer=WhatsAppCustomer(phone=phone), business=WhatsAppBusiness(phone_number_id=pid),
    )
    with test_context.console_session(phone) as (outbox, _trace):
        message_handler.handle_incoming_message(payload)
        return [r["text"] for r in outbox]


def paused(phone: str) -> bool:
    return bot_pause_repo.is_bot_paused(phone)


def shift_clock(pid: str, phone: str, hours: int) -> None:
    ts = (now_almaty() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(config.CONVERSATION_DB_PATH) as conn:
        conn.execute("UPDATE conversations SET updated_at = ? WHERE chat_id = ?", (ts, f"{pid}:{phone}"))


# ── Suites ───────────────────────────────────────────────────────────────────
def run_script(bot: str, messages: list[str]) -> tuple[str, list[tuple[str, list[str]]]]:
    pid, phone = pid_for(bot), new_phone()
    reset(pid, phone)
    log = []
    for m in messages:
        log.append((m, turn(pid, phone, m)))
    return phone, log


def greeting_once(case: dict) -> tuple[bool, str, dict]:
    phone, log = run_script(case["bot"], case["messages"])
    replies = [r for _, rs in log for r in rs]
    greetings = sum(is_greeting(r) for r in replies)
    silent_bad = [m for m, rs in log if not rs and not may_be_silent(m)]
    handovers = sum(is_handover(r) for r in replies) + paused(phone)
    ok = greetings == 1 and not silent_bad and not handovers
    reason = f"greetings={greetings} unanswered={silent_bad} handover={handovers}"
    return ok, reason, {"greetings": greetings, "log": log}


def regreet(case: dict, hours: int) -> tuple[bool, str, dict]:
    pid, phone = pid_for(case["bot"]), new_phone()
    reset(pid, phone)
    log = [(m, turn(pid, phone, m)) for m in case["before"]]
    shift_clock(pid, phone, hours)
    log += [(m, turn(pid, phone, m)) for m in case["after"]]
    greetings = sum(is_greeting(r) for _, rs in log for r in rs)
    expected = 2 if hours >= 24 else 1
    first_after = log[len(case["before"])][1]
    ok = greetings == expected and bool(first_after) and not paused(phone)
    return ok, f"greetings={greetings} expected={expected} first_after={first_after[:1]}", {"log": log}


def faq(case: dict, greet_first: bool) -> tuple[str, str, dict]:
    pid, phone = pid_for(case["bot"]), new_phone()
    reset(pid, phone)
    if greet_first:
        turn(pid, phone, "Сәлеметсіз бе" if case["lang"] == "kk" else "Здравствуйте")
    replies = turn(pid, phone, case["text"])
    text = "\n".join(replies)
    if is_handover(text) or paused(phone):
        return "forwarded", "handover", {"reply": text}
    missing = [p for p in case["expect"] if not re.search(p, text, re.I)]
    # The address is spelled the Kazakh way in Russian replies too («Сығанақ 6Ф»).
    lang_ok = bool(KK_RE.search(ADDRESS_RE.sub("", text))) == (case["lang"] == "kk")
    regreeted = greet_first and is_greeting(text)
    if text and not missing and lang_ok and not regreeted:
        return "correct", "", {"reply": text}
    return "wrong", f"missing={missing} lang_ok={lang_ok} regreeted={regreeted}", {"reply": text}


def evidence(chats: list[dict]) -> list[dict]:
    def one(i_chat):
        i, chat = i_chat
        bot = EVIDENCE_BOTS.get(chat["bot"])
        if not bot:
            return {"chat": i, "skipped": True}
        pid, phone = pid_for(bot), new_phone()
        reset(pid, phone)
        # Consecutive user messages were one batch in production (joined by newlines).
        batches, cur = [], []
        for m in chat["messages"]:
            if m["role"] == "user":
                cur.append(m["content"])
            elif cur:
                batches.append("\n".join(cur))
                cur = []
        if cur:
            batches.append("\n".join(cur))
        replies, signup, errors, log = [], [], 0, []
        for b in batches:
            # A draft before the turn means the reply comes from inside a signup.
            in_signup = academy_repo.get_existing_trial_draft(phone, bot) is not None
            try:
                rs = turn(pid, phone, b)
            except Exception:  # noqa: BLE001
                errors += 1
                rs = []
            errors += sum(r.startswith(ERROR_REPLY) for r in rs)
            replies += rs
            signup += [in_signup] * len(rs)
            log.append((b, rs))
        pairs = [s for a, b, s in zip(replies, replies[1:], signup[1:]) if a.strip() == b.strip()]
        return {
            "chat": i, "greetings": sum(is_greeting(r) for r in replies),
            "identical": pairs.count(False), "identical_in_signup": pairs.count(True),
            "handovers": sum(is_handover(r) for r in replies), "errors": errors, "log": log,
            "baseline_greetings": chat.get("assistant_greetings"),
        }

    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(one, enumerate(chats)))


def judge(results: list[dict]) -> None:
    from openai import OpenAI
    client = OpenAI(api_key=config.OPENAI_API_KEY)
    for r in results:
        if r.get("skipped"):
            continue
        transcript = "\n".join(f"CLIENT: {u}\nBOT: {' | '.join(rs) or '(no reply)'}" for u, rs in r["log"])
        resp = client.chat.completions.create(
            model=config.INTENT_MODEL, reasoning_effort="none",
            messages=[{"role": "system", "content":
                       "You review a WhatsApp chat between a parent and a kids' sports academy bot. "
                       "For each BOT reply answer briefly: does it answer the question, does it re-ask a "
                       "known fact, does it invent facts. Then one overall line. Be concise."},
                      {"role": "user", "content": transcript}],
        )
        print(f"\n--- judge chat {r['chat']} ---\n{resp.choices[0].message.content}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--evidence")
    ap.add_argument("--judge", action="store_true")
    ap.add_argument("--save")
    ap.add_argument("--compare")
    ap.add_argument("--only", help="comma list of suites to run")
    ap.add_argument("--dump", help="write every transcript here (local only: may hold client text)")
    args = ap.parse_args()
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    only = set(args.only.split(",")) if args.only else None
    want = lambda s: only is None or s in only  # noqa: E731
    metrics, failed, dump = {}, [], {}
    pool = ThreadPoolExecutor(max_workers=6)

    if want("greeting_once"):
        res = list(pool.map(greeting_once, cases["greeting_once"]))
        for c, (ok, reason, d) in zip(cases["greeting_once"], res):
            print(f"greeting_once/{c['id']}: {'PASS' if ok else 'FAIL'} {reason}")
            dump[f"greeting_once/{c['id']}"] = d["log"]
        passed = sum(ok for ok, _, _ in res)
        metrics["greeting_once_pass"] = f"{passed}/{len(res)}"
        if passed != len(res):
            failed.append("greeting_once")

    if want("regreet_24h"):
        jobs = [(c, h) for c in cases["regreet_24h"] for h in (25, 23)]
        res = list(pool.map(lambda j: regreet(*j), jobs))
        for (c, h), (ok, reason, d) in zip(jobs, res):
            print(f"regreet_24h/{c['id']}@{h}h: {'PASS' if ok else 'FAIL'} {reason}")
            dump[f"regreet_24h/{c['id']}@{h}h"] = d["log"]
        passed = sum(ok for ok, _, _ in res)
        metrics["regreet_24h_pass"] = f"{passed}/{len(res)}"
        if passed != len(res):
            failed.append("regreet_24h")

    if want("faq_20"):
        jobs = [(c, i % 2 == 1) for i, c in enumerate(cases["faq_20"])]
        res = list(pool.map(lambda j: faq(*j), jobs))
        counts = {"correct": 0, "forwarded": 0, "wrong": 0}
        for (c, g), (verdict, reason, d) in zip(jobs, res):
            counts[verdict] += 1
            print(f"faq_20/{c['id']}{' (greeted)' if g else ''}: {verdict.upper()} {reason} "
                  f"| {d['reply'][:140]!r}")
        metrics.update({f"faq_{k}": v for k, v in counts.items()})
        if counts["correct"] < 18 or counts["wrong"]:
            failed.append("faq_20")

    if args.evidence and want("evidence"):
        chats = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
        res = [r for r in evidence(chats) if not r.get("skipped")]
        for r in res:
            dump[f"evidence/chat{r['chat']}"] = r["log"]
            print(f"evidence/chat{r['chat']}: greetings={r['greetings']} (prod {r['baseline_greetings']}) "
                  f"identical={r['identical']} in_signup={r['identical_in_signup']} handovers={r['handovers']} errors={r['errors']}")
        m = {
            "evidence_chats_multi_greeting": sum(r["greetings"] > 1 for r in res),
            "evidence_identical_replies": sum(r["identical"] for r in res),
            "evidence_identical_in_signup": sum(r["identical_in_signup"] for r in res),
            "evidence_handovers": sum(r["handovers"] for r in res),
            "evidence_errors": sum(r["errors"] for r in res),
            "evidence_chats": len(res),
        }
        metrics.update(m)
        # Handovers are reported, not gated: in the evidence they are live-person
        # requests, irritation and existing clients — legitimate.
        if m["evidence_chats_multi_greeting"] > 1 or m["evidence_identical_replies"] or m["evidence_errors"]:
            failed.append("evidence")
        if args.judge:
            judge(res)

    print("\n=== summary ===")
    base = json.loads(Path(args.compare).read_text(encoding="utf-8")) if args.compare else {}
    print(f"{'metric':36} {'before':>10} {'after':>10}")
    for k, v in metrics.items():
        print(f"{k:36} {str(base.get(k, '-')):>10} {str(v):>10}")
    print("FAILED suites: " + (", ".join(failed) if failed else "none"))
    if args.dump:
        Path(args.dump).write_text(json.dumps(dump, ensure_ascii=False, indent=1), encoding="utf-8")
    if args.save:
        Path(args.save).write_text(json.dumps(metrics, ensure_ascii=False, indent=1), encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
