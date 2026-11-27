#!/bin/sh
# Runs before the files are unpacked. Nothing to prepare: postinstall creates the service
# user and the config, so a failed unpack leaves no half-configured system behind.
exit 0
