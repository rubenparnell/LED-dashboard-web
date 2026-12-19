import os
import sys
from dotenv import load_dotenv

load_dotenv()

from flask import Flask
from flask_login import LoginManager
from flask_migrate import Migrate
from models import db, User
from routes import main as main_bp
from server_broadcaster import init_broadcaster

login_manager = LoginManager()
migrate = Migrate()


def create_app():
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.getenv("FLASK_SECRET_KEY")
    app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL")
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    db.init_app(app)
    login_manager.init_app(app)
    migrate.init_app(app, db)

    login_manager.login_view = "main.login"
    login_manager.login_message_category = "danger"

    app.register_blueprint(main_bp)

    # Skip background MQTT broadcaster during `flask db ...` CLI migrations
    is_db_cli = len(sys.argv) > 1 and "db" in sys.argv[1:3]
    if not is_db_cli:
        init_broadcaster(app)

    return app


app = create_app()


@login_manager.user_loader
def load_user(user_id):
    return db.session.query(User).filter_by(id=user_id).first()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
