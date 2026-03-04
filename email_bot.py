import base64
import json
import os
import pickle
import threading
import time
from datetime import datetime, timedelta

import requests
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build



class SimpleScheduler:
    def __init__(self):
        self._jobs = {}
        self._lock = threading.Lock()

    def add_job(self, func, trigger, run_date=None, id=None, replace_existing=False):
        if trigger != "date":
            raise ValueError("Only date trigger is supported")

        if run_date is None:
            delay = 0
        else:
            delay = max((run_date - datetime.now()).total_seconds(), 0)

        def _run_and_cleanup(job_id):
            try:
                func()
            finally:
                if job_id:
                    with self._lock:
                        self._jobs.pop(job_id, None)

        timer = threading.Timer(delay, _run_and_cleanup, args=(id,))
        timer.daemon = True

        with self._lock:
            if id and replace_existing and id in self._jobs:
                self._jobs[id].cancel()
            if id:
                self._jobs[id] = timer

        timer.start()


scheduler = SimpleScheduler()

OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen3"
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
PROCESSED_FILE = "processed_emails.json"
BOT_STATE = {"awake": False, "checking": False}
WAKE_SECRET = "your-random-password-here"


class EmailBot:
    def __init__(self):
        self.service = self._get_gmail_service()
        self.processed_ids = self._load_processed()

    def _get_gmail_service(self):
        creds = None
        if os.path.exists("token.pickle"):
            with open("token.pickle", "rb") as token:
                creds = pickle.load(token)

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                flow = InstalledAppFlow.from_client_secrets_file(
                    "credentials.json", GMAIL_SCOPES
                )
                creds = flow.run_local_server(port=0)

            with open("token.pickle", "wb") as token:
                pickle.dump(creds, token)

        return build("gmail", "v1", credentials=creds)

    def _load_processed(self):
        if os.path.exists(PROCESSED_FILE):
            with open(PROCESSED_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        return set()

    def _save_processed(self):
        with open(PROCESSED_FILE, "w", encoding="utf-8") as f:
            json.dump(list(self.processed_ids), f)

    def _generate_reply(self, email_content, sender):
        prompt = f"""You are a helpful email assistant. Draft a professional reply to this email.

From: {sender}
Email: {email_content}

Rules:
- Keep it concise (2-3 sentences)
- Professional but friendly tone
- Don't use placeholders like [Your Name]
- Just output the reply text, no subject line"""

        try:
            response = requests.post(
                OLLAMA_URL,
                json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
                timeout=60,
            )
            response.raise_for_status()
            data = response.json()
            return data.get(
                "response",
                "Thank you for your email. I will get back to you shortly.",
            ).strip()
        except Exception as e:
            print(f"Ollama error: {e}")
            return "Thank you for your email. I will get back to you shortly."

    def check_and_respond(self):
        if not BOT_STATE["awake"] or BOT_STATE["checking"]:
            return

        BOT_STATE["checking"] = True
        print(f"[{datetime.now()}] Checking emails...")

        try:
            results = (
                self.service.users()
                .messages()
                .list(userId="me", q="is:unread in:inbox", maxResults=10)
                .execute()
            )

            messages = results.get("messages", [])

            if not messages:
                print("No new messages. Going to sleep.")
                BOT_STATE["awake"] = False
                BOT_STATE["checking"] = False
                return

            print(f"Found {len(messages)} unread messages")

            for msg in messages:
                if msg["id"] in self.processed_ids:
                    continue

                email = (
                    self.service.users().messages().get(userId="me", id=msg["id"]).execute()
                )

                headers = email["payload"].get("headers", [])
                subject = next(
                    (h["value"] for h in headers if h["name"].lower() == "subject"),
                    "No Subject",
                )
                sender = next(
                    (h["value"] for h in headers if h["name"].lower() == "from"),
                    "Unknown",
                )
                thread_id = email["threadId"]

                if "me" in sender.lower() or "louisvanstewert@gmail.com" in sender.lower():
                    self.processed_ids.add(msg["id"])
                    self._save_processed()
                    continue

                body = self._get_body(email["payload"])
                if not body:
                    self.processed_ids.add(msg["id"])
                    self._save_processed()
                    continue

                print(f"Responding to: {subject} from {sender}")

                ai_reply = self._generate_reply(body, sender)
                self._send_reply(sender, subject, ai_reply, thread_id, msg["id"])

                self.processed_ids.add(msg["id"])
                self._save_processed()
                time.sleep(2)

            print("Scheduling next check in 5 minutes...")
            scheduler.add_job(
                self.check_and_respond,
                "date",
                run_date=datetime.now() + timedelta(minutes=5),
                id="next_check",
                replace_existing=True,
            )

        except Exception as e:
            print(f"Error: {e}")

        finally:
            BOT_STATE["checking"] = False

    def _get_body(self, payload):
        if "parts" in payload:
            for part in payload["parts"]:
                if part.get("mimeType") == "text/plain":
                    data = part.get("body", {}).get("data", "")
                    if data:
                        return base64.urlsafe_b64decode(data).decode("utf-8", errors="ignore")
        else:
            data = payload.get("body", {}).get("data", "")
            if data:
                return base64.urlsafe_b64decode(data).decode("utf-8", errors="ignore")
        return ""

    def _send_reply(self, to, subject, body, thread_id, original_id):
        reply_subject = f"Re: {subject}" if not subject.startswith("Re:") else subject
        message_text = f"{body}\n\n---\nSent via AI Assistant"
        raw_message = (
            f"To: {to}\n"
            f"Subject: {reply_subject}\n"
            f"In-Reply-To: {original_id}\n"
            f"References: {original_id}\n\n"
            f"{message_text}"
        )

        message = {
            "raw": base64.urlsafe_b64encode(raw_message.encode("utf-8")).decode("utf-8"),
            "threadId": thread_id,
        }

        self.service.users().messages().send(userId="me", body=message).execute()
        print(f"Sent reply to {to}")


bot = EmailBot()


def _status_payload():
    return {
        "status": "awake" if BOT_STATE["awake"] else "sleeping",
        "checking": BOT_STATE["checking"],
        "processed_emails": len(bot.processed_ids),
    }


class RequestHandler(BaseHTTPRequestHandler):
    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == "/wake":
            params = parse_qs(parsed.query)
            provided_secret = (params.get("key") or [None])[0]

            if provided_secret != WAKE_SECRET:
                self._send_json({"error": "unauthorized"}, status=401)
                return

            if BOT_STATE["awake"]:
                self._send_json({"status": "already_awake"})
                return

            BOT_STATE["awake"] = True
            print("🔔 Bot woken up")
            scheduler.add_job(bot.check_and_respond, "date", run_date=datetime.now())
            self._send_json({"status": "awake", "message": "Bot started. Checking emails now."})
            return

        if parsed.path == "/status":
            self._send_json(_status_payload())
            return

        self._send_json({"error": "not_found"}, status=404)

    def log_message(self, format, *args):
        return


if __name__ == "__main__":
    print("🤖 Email Bot Server starting on http://localhost:5000")
    print("Visit /wake?key=your-password to activate")
    server = ThreadingHTTPServer(("0.0.0.0", 5000), RequestHandler)
    server.serve_forever()
