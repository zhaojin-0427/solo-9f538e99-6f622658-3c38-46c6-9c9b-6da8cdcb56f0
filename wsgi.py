"""本地 / Gunicorn 入口：gunicorn -b 0.0.0.0:8000 wsgi:app"""

from wheel_release import create_app

app = create_app()

if __name__ == "__main__":
    import os

    app.run(
        host=os.environ.get("WHEEL_HOST", "127.0.0.1"),
        port=int(os.environ.get("WHEEL_PORT", "8000")),
        debug=os.environ.get("WHEEL_DEBUG", "0") == "1",
    )
