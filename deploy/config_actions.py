"""Operations available from both the unified setup wizard and its CLI."""

# These operate on the saved deployment even if the wizard has pending edits.
SAVED_ACTIONS = ("sync", "restart", "update-backend", "build-plugins", "hot-update-frontend")

DEPLOYMENT_ACTIONS = (
    "build",
    "rebuild-frontend",
    "deploy",
    "init-deploy",
    "start",
    "pull",
    "init-db",
    "migrate",
    *SAVED_ACTIONS,
)
