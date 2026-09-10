#!/bin/sh
ln -sf ../../tools/pre-commit "$(git rev-parse --git-dir)/hooks/pre-commit" && echo installed
