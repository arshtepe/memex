#!/bin/sh
d="$(git rev-parse --git-dir)/hooks"
ln -sf ../../tools/pre-commit "$d/pre-commit" && ln -sf ../../tools/pre-push "$d/pre-push" && echo installed
