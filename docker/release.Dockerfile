# Build on the exact application runtime used to compile and test this pair.
ARG RUNTIME
FROM ${RUNTIME}
ARG VERSION
ARG BACKEND_REVISION
ARG FRONTEND_REVISION
ARG DEPLOY_REVISION
LABEL org.opencontainers.image.version=$VERSION \
      org.opencontainers.image.revision=$DEPLOY_REVISION \
      org.everunfold.backend.revision=$BACKEND_REVISION \
      org.everunfold.frontend.revision=$FRONTEND_REVISION
COPY --chown=1000:1000 backend /workspace/backend
COPY --chown=1000:1000 frontend /workspace/frontend
COPY --chown=1000:1000 plugins /workspace/plugins
# Host deployments supply /config/runtime.yaml and bind the application copies
# beside the data mounts. Without that file the standalone installer can be run
# directly in the image, with /config and /data mounted on persistent volumes.
EXPOSE 3080
HEALTHCHECK --interval=30s --timeout=12s --start-period=120s --retries=3 \
    CMD ["python", "/opt/everunfold/deploy/release_image.py", "health"]
ENTRYPOINT ["python", "/opt/everunfold/deploy/release_image.py"]
CMD ["serve"]
