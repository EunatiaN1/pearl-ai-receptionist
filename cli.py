"""Talk to Pearl in the terminal:  python cli.py bright-smile-dental"""
import sys
import uuid

from dotenv import load_dotenv

load_dotenv()
from pearl import agent, tenants  # noqa: E402

bid = sys.argv[1] if len(sys.argv) > 1 else next(iter(tenants.TENANTS))
biz = tenants.get(bid)
print(f"Pearl for {biz['name']}  | missing config: {biz['_missing_fields'] or 'none'}  | Ctrl+C to quit\n")
session = f"cli:{uuid.uuid4().hex}"
while True:
    try:
        msg = input("You: ").strip()
    except (EOFError, KeyboardInterrupt):
        break
    if msg:
        print("Pearl:", agent.reply(biz, session, msg, channel="chat")["text"], "\n")
