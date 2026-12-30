#!/bin/bash
# Paste this into Oracle Cloud: Create instance → Show advanced options → Management →
# "Paste cloud-init script". It runs once at first boot as root. Progress: /var/log/mtrends-install.log
curl -fsSL https://raw.githubusercontent.com/Flames-ui/social-media-video-downloader/main/deploy/oracle/install.sh \
  | API_HOST=api.mtrends.online bash > /var/log/mtrends-install.log 2>&1
