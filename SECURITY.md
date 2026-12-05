# Security

opensearch-simulator is a test tool. It keeps everything in the memory of the process that runs it and sends nothing anywhere.
The HTTP server listens on 127.0.0.1 only, without authentication or TLS: do not expose it, and do not put real data in it.

The fixtures in `tests/fixtures` hold invented data and no credentials.

To report a problem, open an issue at https://github.com/phungmanhcuong/opensearch-simulator/issues. For something that should
not be public, use GitHub's private vulnerability reporting on the repository.
