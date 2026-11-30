# Generic Skill Transport

This package contains the EDA-neutral Transport Contract and replaceable Providers.

- `contract.py`: v1.1 Python data types, the base `TransportProvider` Protocol, optional RFS/task/Artifact capability Protocols, and explicit Python ↔ MCP/HTTP JSON response mapping.
- `schemas/operation-response-v1.1.schema.json`: v1.1 JSON wire envelope. Its `state` and structured `error` fields are deliberately distinct from the Python dataclass `status` and string `error` compatibility fields.
- `fake_provider.py`: deterministic in-memory Provider with a root-constrained virtual file system, request-ID de-duplication, seven-state task simulation, audit events, and fault injection.
- `stdio_client.py`: minimal MCP STDIO client for the public AirBridge Gateway tool contract.
- `airbridge_provider.py`: current Host-A Provider mapping the v1.0 Shell/status tools exposed by the credential-managed AirBridge MCP STDIO Gateway. Its ProviderInfo remains explicitly v1.0 until the P2-05 mapping is implemented.

The base Provider Protocol remains small. RFS, task cancellation, and Artifact-RFS are optional capability Protocols; implementations must declare supported capabilities and must not pretend an unsupported operation exists.

The Fake Provider never opens, reads, writes, or deletes host filesystem paths. It uses only in-memory root IDs and relative POSIX-style paths. Its VFS rejects absolute paths, traversal segments, Windows device/drive syntax, ADS syntax, reserved device names, and ambiguous trailing dot/space components. It is a contract-test double, not a substitute for the Host A/B Windows path-security implementation planned for P2-03.

Request IDs are UUIDs. Reusing the same request ID and same normalized payload returns the stored response; reusing the ID with a different operation/payload raises a conflict and records an audit event. An injected response-loss fault can return UNKNOWN after commit; querying the original request ID then recovers the recorded result. The Provider never silently submits a new request ID.

Run tests from the repository root:

```sh
python -m unittest discover -s test -p "test_transport_provider.py" -v
python -m unittest discover -s test -p "test_airbridge_provider.py" -v
```
