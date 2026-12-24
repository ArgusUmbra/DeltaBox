# Security policy

DeltaBox is experimental. Only the latest version on `main` receives fixes.

## Reporting a vulnerability

Please don't open a public issue. On GitHub, open the repository's **Security** tab and choose **Report a vulnerability**. Include the version, the steps to reproduce the problem and its effect. Leave out private recordings and location details.

Useful examples: a way to change sealed evidence without verification noticing, unsafe handling of malformed session files or USB data, or an unintended disclosure of private data.

## What the seal does and doesn't do

Each session is sealed with SHA-256 hashes. They reveal changes when compared with a trusted copy of the seal. The seal is not a digital signature. It does not prove who made a recording, or when or where, and someone able to replace every file could also replace the seal.

The app doesn't request internet permission. Session files are not encrypted, so protect the storage drive.
