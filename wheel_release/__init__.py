"""Flask 应用工厂。"""

from __future__ import annotations

import os
from typing import Any

from flask import Flask, render_template

from .db import close_db, init_db
from .logic import format_num


def create_app(config: dict[str, Any] | None = None) -> Flask:
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.config.update(
        SECRET_KEY=os.environ.get("WHEEL_SECRET_KEY", "wheel-release-demo-secret-key"),
        DATABASE=os.environ.get(
            "WHEEL_DB_PATH", os.path.join(project_root, "data", "wheel.db")
        ),
        # SQLite 写忙时的短等毫秒数；0 = 不等待直接退回。可用环境变量调小以便当场退回。
        BUSY_TIMEOUT_MS=int(os.environ.get("WHEEL_BUSY_TIMEOUT", "5000")),
        MAX_CONTENT_LENGTH=8 * 1024 * 1024,
    )
    if config:
        app.config.update(config)

    # 启动即确保 SQLite 表结构存在（Docker 卷挂载后同样适用）
    init_db(app.config["DATABASE"])

    app.teardown_appcontext(close_db)

    from .web import bp

    app.register_blueprint(bp)

    app.jinja_env.filters["fmt"] = format_num

    @app.template_filter("signed")
    def _signed(value: object) -> str:
        try:
            return f"{float(value):+g}"
        except (TypeError, ValueError):
            return ""

    @app.errorhandler(404)
    def _not_found(_err: Any) -> Any:
        return render_template("404.html"), 404

    return app
