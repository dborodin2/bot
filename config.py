import os
from dotenv import load_dotenv

load_dotenv()

DATABASE_NAME = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'vpn_bot.db')