# The plugin folder as an image, for mounting as a Kubernetes image volume at
# $HERMES_HOME/plugins/zulip. The image's root is the plugin directory.
FROM scratch
COPY zulip/ /
