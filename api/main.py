import os
import sys
import logging

from api.logging_config import setup_logging

# Configure logging
setup_logging()
logger = logging.getLogger(__name__)

# Configure watchfiles logger to show file paths
watchfiles_logger = logging.getLogger("watchfiles.main")
watchfiles_logger.setLevel(logging.DEBUG)  # Enable DEBUG to see file paths

# Add the current directory to the path so we can import the api package
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Apply watchfiles monkey patch BEFORE uvicorn import
is_development = os.environ.get("NODE_ENV") != "production"
if is_development:
    import watchfiles
    current_dir = os.path.dirname(os.path.abspath(__file__))
    logs_dir = os.path.join(current_dir, "logs")
    
    original_watch = watchfiles.watch
    def patched_watch(*args, **kwargs):
        # Only watch the api directory but exclude logs subdirectory
        # Instead of watching the entire api directory, watch specific subdirectories
        api_subdirs = []
        for item in os.listdir(current_dir):
            item_path = os.path.join(current_dir, item)
            if os.path.isdir(item_path) and item != "logs":
                api_subdirs.append(item_path)
            elif os.path.isfile(item_path) and item.endswith(".py"):
                api_subdirs.append(item_path)
        
        return original_watch(*api_subdirs, **kwargs)
    watchfiles.watch = patched_watch

import uvicorn

if __name__ == "__main__":
    # PORT must be set via .env (committed) or .env.local. No default in code.
    _port_env = os.environ.get("PORT")
    if not _port_env:
        sys.exit(
            "PORT is not set. Run via ./start.sh or ./scripts/start.sh "
            "(both load .env), or restore .env from .env.example."
        )
    port = int(_port_env)
    # Single-ingress (docs/SINGLE_INGRESS_IMPL.md S6): bind is env-tunable so
    # the container can bind the backend to loopback only (the co-located
    # Next proxy is the sole public ingress). Default stays 0.0.0.0 for the
    # dev stack and any host that publishes the backend directly.
    host = os.environ.get("PRELUDE_BIND_HOST", "0.0.0.0")

    # Import the app here to ensure environment variables are set first
    from api.api import app

    logger.info(f"Starting Streaming API on {host}:{port}")

    # Run the FastAPI app with uvicorn
    uvicorn.run(
        "api.api:app",
        host=host,
        port=port,
        reload=is_development,
        reload_excludes=["**/logs/*", "**/__pycache__/*", "**/*.pyc"] if is_development else None,
    )
