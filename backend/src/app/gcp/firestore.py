"""
Firestore client wrapper usable in synchronous or asynchronous mode.

    sync_db = FirestoreClient()                 # methods return results
    async_db = FirestoreClient(is_async=True)   # methods return awaitables

    doc = sync_db.get_document("my_collection", "my_id")
    doc = await async_db.get_document("my_collection", "my_id")

How one implementation serves both modes
----------------------------------------
Each public method's logic is written once, as a generator that `yield`s
every Firestore call it makes:

    doc = yield doc_ref.get()

In sync mode, `doc_ref.get()` has already run and returned a snapshot, so the
runner just hands that value back. In async mode, it returned a coroutine,
which the runner awaits before handing back the snapshot. Streams (which are
iterators in sync mode and async iterators in async mode) are yielded wrapped
in `_Drain`, and the runner collects them into a list either way. Errors from
an awaited call are thrown back into the generator at the `yield`, so
`try`/`except` around a `yield` behaves the same in both modes.
"""

import functools
import inspect
import logging
from collections.abc import Awaitable, Callable, Generator, Iterator
from datetime import datetime
from typing import Any

from google.api_core import exceptions
from google.cloud import firestore
from google.cloud.firestore import FieldFilter

logger = logging.getLogger(__name__)

# A method's return value: the result itself in sync mode, an awaitable of it in async mode.
type Result[T] = T | Awaitable[T]

# Operators Firestore's `Query.where` accepts.
_ALLOWED_OPERATORS = frozenset(
    {"==", "!=", "<", "<=", ">", ">=", "in", "not-in", "array-contains", "array-contains-any"}
)

# Firestore's hard limit on the number of writes in a single batch commit.
_BATCH_WRITE_LIMIT = 500

# Subcollection path, formatted with a method's bound arguments.
_SUB_PATH = "'{parent_collection}/{parent_id}/{sub_collection}'"


# ----------------------------------------------------------------------
# Sync/async runner
# ----------------------------------------------------------------------

class _Drain:
    """Yielded by an operation to have the runner collect a query stream
    (sync iterator or async iterator) into a list."""

    __slots__ = ("stream",)

    def __init__(self, stream: Any):
        self.stream = stream


type _Steps[T] = Generator[Any, Any, T]


def _run_sync[T](steps: _Steps[T]) -> T:
    """Drive an operation whose Firestore calls have already executed."""
    try:
        step = steps.send(None)
        while True:
            try:
                result = list(step.stream) if isinstance(step, _Drain) else step
            except Exception as e:
                step = steps.throw(e)
                continue
            step = steps.send(result)
    except StopIteration as done:
        return done.value


async def _run_async[T](steps: _Steps[T]) -> T:
    """Drive an operation whose Firestore calls return coroutines / async streams."""
    try:
        step = steps.send(None)
        while True:
            try:
                if isinstance(step, _Drain):
                    result = [item async for item in step.stream]
                else:
                    result = await step
            except Exception as e:
                step = steps.throw(e)
                continue
            step = steps.send(result)
    except StopIteration as done:
        return done.value


def _operation(action: str) -> Callable[[Callable[..., _Steps[Any]]], Callable[..., Any]]:
    """
    Turn an operation generator into a public method that runs it in the
    client's mode, and logs Firestore API errors before re-raising them.

    `action` describes the operation and is formatted with the method's bound
    arguments, e.g. "creating document in collection '{collection_name}'".
    `ValueError`s (input validation) are re-raised without being logged.
    """

    def decorator(func: Callable[..., _Steps[Any]]) -> Callable[..., Any]:
        signature = inspect.signature(func)

        def log(error: Exception, args: tuple, kwargs: dict) -> None:
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            description = action.format(**bound.arguments)

            if isinstance(error, exceptions.PermissionDenied):
                message = "Permission denied %s. Check Firestore IAM permissions: %s"
            elif isinstance(error, exceptions.Unauthenticated):
                message = "Authentication failed %s: %s"
            elif isinstance(error, exceptions.DeadlineExceeded):
                message = "Timeout %s: %s"
            else:
                message = "Unexpected error %s: %s"

            logger.error(message, description, error, exc_info=True)

        @functools.wraps(func)
        def wrapper(self: "FirestoreClient", *args: Any, **kwargs: Any) -> Any:
            steps = func(self, *args, **kwargs)

            if self.is_async:

                async def run() -> Any:
                    try:
                        return await _run_async(steps)
                    except ValueError:
                        raise
                    except Exception as e:
                        log(e, (self, *args), kwargs)
                        raise

                return run()

            try:
                return _run_sync(steps)
            except ValueError:
                raise
            except Exception as e:
                log(e, (self, *args), kwargs)
                raise

        return wrapper

    return decorator


# ----------------------------------------------------------------------
# Validation and query helpers
# ----------------------------------------------------------------------

def _chunked(items: list, size: int) -> Iterator[list]:
    """Yield successive `size`-sized slices of `items`."""
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _require_str(name: str, value: object) -> None:
    """Raise ValueError unless `value` is a non-empty string."""
    if not value or not isinstance(value, str):
        raise ValueError(f"{name} must be a non-empty string")


def _require_data(data: object) -> None:
    """Raise ValueError unless `data` is a non-empty dict."""
    if not isinstance(data, dict):
        raise ValueError("data must be a dictionary")
    if not data:
        raise ValueError("data dictionary cannot be empty")


def _require_params(params: object) -> None:
    """Raise ValueError unless `params` is a non-empty dict."""
    if not isinstance(params, dict):
        raise ValueError("params must be a dictionary")
    if not params:
        raise ValueError("params dictionary cannot be empty")


def _require_optional_params(params: object) -> None:
    """Raise ValueError unless `params` is a dict or None."""
    if params is not None and not isinstance(params, dict):
        raise ValueError("params must be a dictionary or None")


def _require_scoping_params(params: object) -> None:
    """
    Raise ValueError unless `params` is a non-empty dict with no `None`/`""`
    values. Guards bulk deletes against wiping a whole collection unfiltered,
    or on an accidentally blank filter value.
    """
    if (
        not isinstance(params, dict)
        or not params
        or any(value is None or value == "" for value in params.values())
    ):
        raise ValueError(
            "params must be a non-empty dict of non-blank values — refuses "
            "to delete an entire collection unfiltered"
        )


def _validate_operator_params(params: dict | None) -> None:
    """
    Check every list/tuple value in `params` is a sequence of
    `(operator, value)` pairs using an allowed operator. Run this before
    building a query, so a malformed param never produces a partial query.
    """
    for field, value in (params or {}).items():
        if not isinstance(value, (list, tuple)):
            continue
        for pair in value:
            if (
                not isinstance(pair, (list, tuple))
                or len(pair) != 2
                or pair[0] not in _ALLOWED_OPERATORS
            ):
                raise ValueError(f"params[{field}] must be a list of (operator, value) pairs")


def _apply_equality_filters(query: Any, params: dict | None) -> Any:
    """Add a `field == value` filter to `query` for every item in `params`."""
    for field, value in (params or {}).items():
        query = query.where(filter=FieldFilter(field, "==", value))
    return query


def _apply_operator_filters(query: Any, params: dict | None) -> Any:
    """
    Add filters to `query` from `params`: a plain value means equality, a
    list/tuple of `(operator, value)` pairs adds one filter per pair. Call
    `_validate_operator_params` first.
    """
    for field, value in (params or {}).items():
        if isinstance(value, (list, tuple)):
            for operator, operand in value:
                query = query.where(filter=FieldFilter(field, operator, operand))
        else:
            query = query.where(filter=FieldFilter(field, "==", value))
    return query


def _parse_moment(value: object) -> datetime | None:
    """Return `value` as an aware datetime (a datetime, or an ISO 8601 string
    with an offset such as `Z`), or None if it is neither."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    return None


def _lease_expired(lease: dict, now: datetime) -> bool:
    """True if the lease document's `expires_at` is at or before `now`, or
    cannot be read as an aware date (a damaged lease never blocks forever)."""
    expires_at = _parse_moment(lease.get("expires_at"))
    if expires_at is None:
        logger.warning("Lease document has no readable 'expires_at': treated as expired")
        return True
    return expires_at <= now


def _log_if_contention(error: ValueError) -> None:
    """Log a transaction whose attempts were all aborted by concurrent writes
    (the SDK's `ValueError` caused by `exceptions.Aborted`) as a transient
    error; any other `ValueError` (bad input) is left unlogged."""
    if isinstance(error.__cause__, exceptions.Aborted):
        logger.warning(
            "Firestore transaction aborted by contention on every attempt (transient)"
        )


def _with_id(snapshot: Any) -> dict:
    """Return a document snapshot's data with its document ID added under 'id'."""
    data = snapshot.to_dict() or {}
    data["id"] = snapshot.id
    return data


# ----------------------------------------------------------------------
# Client
# ----------------------------------------------------------------------

class FirestoreClient:
    """
    Thin wrapper around the Firestore SDK, in synchronous or asynchronous mode.

    With `is_async=False` (the default) it wraps `google.cloud.firestore.Client`
    and every method blocks until Firestore answers and returns the result:
    use it from plain `def` code (scripts, sync endpoints, worker threads).

    With `is_async=True` it wraps `google.cloud.firestore.AsyncClient` and
    every method returns an awaitable: use it from `async def` code, where it
    lets the event loop keep serving other work while Firestore answers.

    Both modes run the exact same logic, so arguments, return values,
    validation and errors are identical; only "returns X" becomes "returns an
    awaitable of X". In async mode, invalid arguments raise `ValueError` when
    the call is awaited.

    Routing all Firestore access through this class keeps the SDK behind one
    interface that is easy to mock in tests. Collections are created
    implicitly when their first document is written (standard Firestore
    behavior).

    The underlying SDK client is created lazily (only on first use) and can be
    injected, so importing or instantiating this class never opens a GCP
    connection and tests can pass a fake client.

    Errors from the Firestore API are logged and re-raised unchanged
    (`exceptions.PermissionDenied`, `Unauthenticated`, `DeadlineExceeded`, or
    any other `google.api_core` error). Invalid arguments raise `ValueError`.
    """

    def __init__(
        self,
        is_async: bool = False,
        client: firestore.Client | firestore.AsyncClient | None = None,
    ):
        """
        Args:
            is_async: False (default) for a blocking client, True for an
                asynchronous one whose methods must be awaited.
            client: An already-constructed SDK client matching `is_async`
                (or a test double). If omitted, a `firestore.Client` or
                `firestore.AsyncClient` is created on first access via
                `self.client`, using Application Default Credentials
                (default project and database).
        """
        self._is_async = is_async
        self._client = client

    @property
    def is_async(self) -> bool:
        """True if methods return awaitables, False if they return results directly."""
        return self._is_async

    @property
    def client(self) -> firestore.Client | firestore.AsyncClient:
        """The underlying SDK client (`AsyncClient` in async mode), created on first use."""
        if self._client is None:
            mode = "async" if self._is_async else "sync"
            logger.info(f"Initializing {mode} Firestore client (default ADC project/database)")
            self._client = firestore.AsyncClient() if self._is_async else firestore.Client()
        return self._client

    # ------------------------------------------------------------------
    # Top-level collections
    # ------------------------------------------------------------------

    @_operation("creating document in collection '{collection_name}'")
    def create_document(
        self, collection_name: str, data: dict, document_id: str | None = None
    ) -> Result[str]:
        """
        Create a new document in `collection_name`.

        Args:
            collection_name: Name of the collection
            data: Document data (must be a non-empty dict)
            document_id: Optional document ID. Auto-generated if not provided.

        Returns:
            str: The document ID (provided or auto-generated).

        Raises:
            ValueError: If collection_name or data is invalid
            exceptions.AlreadyExists: If document_id is given and that document
                already exists (it is never overwritten)
        """
        _require_str("collection_name", collection_name)
        _require_data(data)

        logger.info(f"Creating document in collection '{collection_name}'")

        collection_ref = self.client.collection(collection_name)
        if document_id:
            doc_ref = collection_ref.document(document_id)
            # `create()` raises AlreadyExists instead of overwriting.
            yield doc_ref.create(data)
        else:
            _, doc_ref = yield collection_ref.add(data)

        logger.info(
            f"Successfully created document with ID '{doc_ref.id}' "
            f"in collection '{collection_name}'"
        )
        return doc_ref.id

    @_operation("searching collection '{collection_name}'")
    def find_document(self, collection_name: str, params: dict) -> Result[dict | None]:
        """
        Find the first document in `collection_name` matching every field in
        `params` (AND logic, equality only).

        Args:
            collection_name: Name of the collection
            params: Non-empty dict of field-value pairs to match

        Returns:
            dict | None: The document data (including 'id'), or None if nothing matches.

        Raises:
            ValueError: If collection_name or params is invalid
        """
        _require_str("collection_name", collection_name)
        _require_params(params)

        logger.info(
            f"Searching for document in collection '{collection_name}' "
            f"on fields: {list(params)}"
        )

        query = _apply_equality_filters(self.client.collection(collection_name), params)
        docs = yield _Drain(query.limit(1).stream())

        if not docs:
            logger.info(
                f"No matching document found in collection '{collection_name}' "
                f"on fields: {list(params)}"
            )
            return None

        logger.info(
            f"Found matching document with ID '{docs[0].id}' in collection '{collection_name}'"
        )
        return _with_id(docs[0])

    @_operation("listing collection '{collection_name}'")
    def find_documents(
        self, collection_name: str, params: dict | None = None
    ) -> Result[list[dict]]:
        """
        Find every document in `collection_name` matching every field in
        `params` (AND logic, equality only). With no (or empty) `params`,
        every document in the collection is returned.

        Args:
            collection_name: Name of the collection
            params: Optional dict of field-value pairs to match

        Returns:
            list[dict]: Document data (including 'id') for every match, in no
                particular order.

        Raises:
            ValueError: If collection_name or params is invalid
        """
        _require_str("collection_name", collection_name)
        _require_optional_params(params)

        logger.info(
            f"Listing documents in collection '{collection_name}' "
            f"on fields: {list(params or {})}"
        )

        query = _apply_equality_filters(self.client.collection(collection_name), params)
        docs = yield _Drain(query.stream())
        results = [_with_id(doc) for doc in docs]

        logger.info(f"Found {len(results)} document(s) in collection '{collection_name}'")
        return results

    @_operation("retrieving document '{document_id}' from collection '{collection_name}'")
    def get_document(self, collection_name: str, document_id: str) -> Result[dict | None]:
        """
        Retrieve a document by ID.

        Args:
            collection_name: Name of the collection
            document_id: Firestore document ID

        Returns:
            dict | None: The document data (including 'id'), or None if it doesn't exist.

        Raises:
            ValueError: If collection_name or document_id is invalid
        """
        _require_str("collection_name", collection_name)
        _require_str("document_id", document_id)

        logger.info(f"Retrieving document '{document_id}' from collection '{collection_name}'")

        doc = yield self.client.collection(collection_name).document(document_id).get()
        if not doc.exists:
            logger.info(f"Document '{document_id}' not found in collection '{collection_name}'")
            return None

        logger.info(
            f"Successfully retrieved document '{document_id}' from collection '{collection_name}'"
        )
        return _with_id(doc)

    @_operation("batch-retrieving documents from collection '{collection_name}'")
    def get_documents(
        self, collection_name: str, document_ids: list[str]
    ) -> Result[dict[str, dict]]:
        """
        Retrieve several documents by ID in a single round trip (`get_all`).

        Duplicate IDs are fetched once and blank IDs are skipped; callers that
        must reject blank IDs should validate before calling this.

        Args:
            collection_name: Name of the collection
            document_ids: Document IDs to fetch

        Returns:
            dict[str, dict]: `document_id -> document data (including 'id')`
                for every ID that exists. Missing IDs are absent from the result.

        Raises:
            ValueError: If collection_name or document_ids is invalid
        """
        _require_str("collection_name", collection_name)
        if not isinstance(document_ids, list):
            raise ValueError("document_ids must be a list")

        ids = sorted({doc_id for doc_id in document_ids if doc_id})
        if not ids:
            return {}

        logger.info(
            f"Batch-retrieving {len(ids)} document(s) from collection '{collection_name}'"
        )

        collection_ref = self.client.collection(collection_name)
        refs = [collection_ref.document(doc_id) for doc_id in ids]
        snapshots = yield _Drain(self.client.get_all(refs))

        results = {snapshot.id: _with_id(snapshot) for snapshot in snapshots if snapshot.exists}

        logger.info(
            f"Successfully batch-retrieved {len(results)}/{len(ids)} document(s) "
            f"from collection '{collection_name}'"
        )
        return results

    @_operation("updating document '{document_id}' in collection '{collection_name}'")
    def update_document(
        self, collection_name: str, document_id: str, data: dict
    ) -> Result[bool]:
        """
        Update fields of an existing document.

        Uses Firestore's `update()`: only the supplied top-level fields are
        overwritten and any fields not present in `data` are left untouched.
        A dict value replaces that whole map field (it is not deep-merged);
        use dotted keys (e.g. `{"address.city": "Paris"}`) to patch nested
        fields. The existence check and the write are atomic, so a missing
        document is never created.

        Args:
            collection_name: Name of the collection
            document_id: Firestore document ID
            data: Non-empty dict of fields to update

        Returns:
            bool: True if the document existed and was updated, False if it
                doesn't exist (nothing is written).

        Raises:
            ValueError: If collection_name, document_id or data is invalid
        """
        _require_str("collection_name", collection_name)
        _require_str("document_id", document_id)
        _require_data(data)

        logger.info(f"Updating document '{document_id}' in collection '{collection_name}'")

        doc_ref = self.client.collection(collection_name).document(document_id)
        try:
            yield doc_ref.update(data)
        except exceptions.NotFound:
            logger.info(
                f"Document '{document_id}' not found in collection "
                f"'{collection_name}', nothing to update"
            )
            return False

        logger.info(
            f"Successfully updated document '{document_id}' in collection '{collection_name}'"
        )
        return True

    @_operation("deleting document '{document_id}' from collection '{collection_name}'")
    def delete_document(self, collection_name: str, document_id: str) -> Result[bool]:
        """
        Delete a document by ID.

        Args:
            collection_name: Name of the collection
            document_id: Firestore document ID

        Returns:
            bool: True if the document was deleted, False if it didn't exist.

        Raises:
            ValueError: If collection_name or document_id is invalid
        """
        _require_str("collection_name", collection_name)
        _require_str("document_id", document_id)

        logger.info(f"Deleting document '{document_id}' from collection '{collection_name}'")

        doc_ref = self.client.collection(collection_name).document(document_id)
        doc = yield doc_ref.get()
        if not doc.exists:
            logger.info(
                f"Document '{document_id}' not found in collection "
                f"'{collection_name}', nothing to delete"
            )
            return False

        yield doc_ref.delete()

        logger.info(
            f"Successfully deleted document '{document_id}' from collection '{collection_name}'"
        )
        return True

    # ------------------------------------------------------------------
    # Batch and recursive deletes
    #
    # Remove many documents without a round trip per document. Batches are
    # chunked to Firestore's limit of 500 operations per commit.
    # ------------------------------------------------------------------

    def _batch_delete_steps(self, refs: list) -> _Steps[int]:
        """Delete `refs` in batches of at most `_BATCH_WRITE_LIMIT`; shared by
        every bulk-delete method."""
        deleted = 0
        for chunk in _chunked(refs, _BATCH_WRITE_LIMIT):
            batch = self.client.batch()
            for ref in chunk:
                batch.delete(ref)
            yield batch.commit()
            deleted += len(chunk)

        if deleted:
            logger.info(f"Batch-deleted {deleted} document(s)")
        return deleted

    @_operation("during batch delete")
    def batch_delete(self, refs: list) -> Result[int]:
        """
        Delete a list of document references with batched writes, chunked to
        at most `_BATCH_WRITE_LIMIT` (500) operations per commit.

        Deleting a reference that doesn't exist is a no-op in Firestore, so the
        returned count is the number of delete operations submitted, not a
        verified count of documents that existed.

        Args:
            refs: Document references to delete, built from `self.client`

        Returns:
            int: Number of delete operations submitted.
        """
        return (yield from self._batch_delete_steps(refs))

    @_operation("deleting matching documents from collection '{collection_name}'")
    def delete_matching_documents(
        self, collection_name: str, params: dict, page_size: int = _BATCH_WRITE_LIMIT
    ) -> Result[int]:
        """
        Delete every document in `collection_name` matching every field in
        `params` (AND logic, equality only), one page at a time.

        Each page is fetched keys-only (`select([])`, no field data) and
        batch-deleted, and the query is repeated until it comes back empty, so
        at most one page of IDs is held in memory regardless of how many
        documents match.

        `params` must be non-empty and no value may be `None` or `""`: this
        refuses to wipe a whole collection unfiltered, or on an accidentally
        blank scoping value (e.g. a caller that forgot to set a filter field).

        Args:
            collection_name: Name of the collection
            params: Non-empty dict of non-blank field-value pairs to match
            page_size: Max documents fetched and deleted per round trip

        Returns:
            int: Total number of documents deleted.

        Raises:
            ValueError: If collection_name or params is invalid, empty or blank
        """
        _require_str("collection_name", collection_name)
        _require_scoping_params(params)

        collection_ref = self.client.collection(collection_name)
        deleted = 0
        while True:
            query = _apply_equality_filters(collection_ref, params)
            page = yield _Drain(query.select([]).limit(page_size).stream())
            if not page:
                break
            deleted += yield from self._batch_delete_steps(
                [collection_ref.document(snapshot.id) for snapshot in page]
            )

        logger.info(
            f"Deleted {deleted} document(s) from collection '{collection_name}' "
            f"matching fields: {list(params)}"
        )
        return deleted

    @_operation("deleting subcollection " + _SUB_PATH)
    def delete_subcollection(
        self, parent_collection: str, parent_id: str, sub_collection: str
    ) -> Result[int]:
        """
        Delete every document in `parent_collection/parent_id/sub_collection`
        with a batched delete.

        This loads every document ID in the subcollection into memory first
        (keys only, no field data), so use it only for subcollections known to
        stay small. For one that can grow without bound, use
        `recursive_delete_document` on the parent (with `count_subdocuments`
        beforehand if a count is needed).

        Args:
            parent_collection: Name of the top-level collection
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection

        Returns:
            int: Number of documents deleted.

        Raises:
            ValueError: If any path part is invalid
        """
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        snapshots = yield _Drain(collection_ref.select([]).stream())
        return (
            yield from self._batch_delete_steps(
                [collection_ref.document(snapshot.id) for snapshot in snapshots]
            )
        )

    @_operation("counting subcollection " + _SUB_PATH)
    def count_subdocuments(
        self, parent_collection: str, parent_id: str, sub_collection: str
    ) -> Result[int]:
        """
        Count the documents in `parent_collection/parent_id/sub_collection`
        with a `count()` aggregation query: one round trip, no document data
        transferred.

        Args:
            parent_collection: Name of the top-level collection
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection

        Returns:
            int: Number of documents currently in the subcollection.

        Raises:
            ValueError: If any path part is invalid
        """
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        result = yield collection_ref.count().get()
        return int(result[0][0].value)

    @_operation("during recursive delete of '{collection_name}/{document_id}'")
    def recursive_delete_document(self, collection_name: str, document_id: str) -> Result[int]:
        """
        Delete a document and everything nested under it (every
        subcollection, recursively) with Firestore's `recursive_delete`, which
        streams the deletes without holding the tree in memory.

        Safe to call when the parent document itself has no data or doesn't
        exist; only its descendants (if any) are deleted.

        Args:
            collection_name: Name of the top-level collection
            document_id: ID of the document to delete along with its subtree

        Returns:
            int: Total number of documents deleted (the parent, if it had
                data, plus every descendant). This total isn't broken down
                by subcollection; call `count_subdocuments` first if you need
                a per-subcollection count.

        Raises:
            ValueError: If collection_name or document_id is invalid
        """
        _require_str("collection_name", collection_name)
        _require_str("document_id", document_id)

        doc_ref = self.client.collection(collection_name).document(document_id)
        total = yield self.client.recursive_delete(doc_ref)
        logger.info(
            f"Recursively deleted {total} document(s) under '{collection_name}/{document_id}'"
        )
        return total

    # ------------------------------------------------------------------
    # Subcollections
    #
    # Mirror the top-level methods, for documents nested under a parent
    # document (`{parent_collection}/{parent_id}/{sub_collection}/{document_id}`).
    # Each takes the parent path (`parent_collection`, `parent_id`,
    # `sub_collection`) plus the same arguments as its top-level counterpart.
    # ------------------------------------------------------------------

    def _sub_collection_ref(
        self, parent_collection: str, parent_id: str, sub_collection: str
    ) -> firestore.CollectionReference | firestore.AsyncCollectionReference:
        """Resolve `parent_collection/parent_id/sub_collection` to a collection
        reference, validating every path part. Builds a reference only, no I/O."""
        _require_str("parent_collection", parent_collection)
        _require_str("parent_id", parent_id)
        _require_str("sub_collection", sub_collection)

        return (
            self.client.collection(parent_collection)
            .document(parent_id)
            .collection(sub_collection)
        )

    @_operation("creating document in subcollection " + _SUB_PATH)
    def create_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        data: dict,
        document_id: str | None = None,
    ) -> Result[str]:
        """
        Create a new document in `parent_collection/parent_id/sub_collection`.

        Args:
            parent_collection: Name of the top-level collection
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection
            data: Document data (must be a non-empty dict)
            document_id: Optional document ID. Auto-generated if not provided.

        Returns:
            str: The document ID (provided or auto-generated).

        Raises:
            ValueError: If any path part or data is invalid
            exceptions.AlreadyExists: If document_id is given and that document
                already exists (it is never overwritten)
        """
        _require_data(data)
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        path = f"'{parent_collection}/{parent_id}/{sub_collection}'"

        logger.info(f"Creating document in subcollection {path}")

        if document_id:
            doc_ref = collection_ref.document(document_id)
            # `create()` raises AlreadyExists instead of overwriting.
            yield doc_ref.create(data)
        else:
            _, doc_ref = yield collection_ref.add(data)

        logger.info(f"Successfully created document with ID '{doc_ref.id}' in subcollection {path}")
        return doc_ref.id

    @_operation("retrieving document '{document_id}' from subcollection " + _SUB_PATH)
    def get_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        document_id: str,
    ) -> Result[dict | None]:
        """
        Retrieve a document by ID from `parent_collection/parent_id/sub_collection`.

        Args:
            parent_collection: Name of the top-level collection
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection
            document_id: Firestore document ID

        Returns:
            dict | None: The document data (including 'id'), or None if it doesn't exist.

        Raises:
            ValueError: If any path part is invalid
        """
        _require_str("document_id", document_id)
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        path = f"'{parent_collection}/{parent_id}/{sub_collection}'"

        logger.info(f"Retrieving document '{document_id}' from subcollection {path}")

        doc = yield collection_ref.document(document_id).get()
        if not doc.exists:
            logger.info(f"Document '{document_id}' not found in subcollection {path}")
            return None

        logger.info(f"Successfully retrieved document '{document_id}' from subcollection {path}")
        return _with_id(doc)

    @_operation("listing subcollection " + _SUB_PATH)
    def find_subdocuments(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        params: dict | None = None,
    ) -> Result[list[dict]]:
        """
        Find every document in `parent_collection/parent_id/sub_collection`
        matching all of `params` (AND logic). With no (or empty) `params`,
        every document in the subcollection is returned.

        Each `params` value is either a plain value (equality) or a list/tuple
        of `(operator, value)` pairs applied to that field, e.g. for a date
        range. `operator` must be one of: `==`, `!=`, `<`, `<=`, `>`, `>=`,
        `in`, `not-in`, `array-contains`, `array-contains-any`. Because a
        list/tuple value is read as `(operator, value)` pairs, equality
        against an array-valued field must be written as `[("==", [...])]`.

        Args:
            parent_collection: Name of the top-level collection
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection
            params: Optional dict of field filters (plain values or
                `(operator, value)` pairs)

        Returns:
            list[dict]: Document data (including 'id') for every match, in no
                particular order.

        Raises:
            ValueError: If any path part or params is invalid, or an
                unsupported operator is used
        """
        _require_optional_params(params)
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        path = f"'{parent_collection}/{parent_id}/{sub_collection}'"

        logger.info(f"Listing documents in subcollection {path} on fields: {list(params or {})}")

        _validate_operator_params(params)
        query = _apply_operator_filters(collection_ref, params)
        docs = yield _Drain(query.stream())
        results = [_with_id(doc) for doc in docs]

        logger.info(f"Found {len(results)} document(s) in subcollection {path}")
        return results

    @_operation("updating document '{document_id}' in subcollection " + _SUB_PATH)
    def update_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        document_id: str,
        data: dict,
    ) -> Result[bool]:
        """
        Update fields of an existing document in
        `parent_collection/parent_id/sub_collection` (uses `update()`, same
        semantics as `update_document`).

        Args:
            parent_collection: Name of the top-level collection
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection
            document_id: Firestore document ID
            data: Non-empty dict of fields to update

        Returns:
            bool: True if the document existed and was updated, False if it
                doesn't exist (nothing is written).

        Raises:
            ValueError: If any path part or data is invalid
        """
        _require_str("document_id", document_id)
        _require_data(data)
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        path = f"'{parent_collection}/{parent_id}/{sub_collection}'"

        logger.info(f"Updating document '{document_id}' in subcollection {path}")

        try:
            yield collection_ref.document(document_id).update(data)
        except exceptions.NotFound:
            logger.info(
                f"Document '{document_id}' not found in subcollection {path}, nothing to update"
            )
            return False

        logger.info(f"Successfully updated document '{document_id}' in subcollection {path}")
        return True

    @_operation("deleting document '{document_id}' from subcollection " + _SUB_PATH)
    def delete_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        document_id: str,
    ) -> Result[bool]:
        """
        Delete a document by ID from `parent_collection/parent_id/sub_collection`.

        Args:
            parent_collection: Name of the top-level collection
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection
            document_id: Firestore document ID

        Returns:
            bool: True if the document was deleted, False if it didn't exist.

        Raises:
            ValueError: If any path part is invalid
        """
        _require_str("document_id", document_id)
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        path = f"'{parent_collection}/{parent_id}/{sub_collection}'"

        logger.info(f"Deleting document '{document_id}' from subcollection {path}")

        doc_ref = collection_ref.document(document_id)
        doc = yield doc_ref.get()
        if not doc.exists:
            logger.info(
                f"Document '{document_id}' not found in subcollection {path}, nothing to delete"
            )
            return False

        yield doc_ref.delete()

        logger.info(f"Successfully deleted document '{document_id}' from subcollection {path}")
        return True

    # ------------------------------------------------------------------
    # Leases
    #
    # A lease document `{holder, expires_at, ...}` grants one holder the
    # exclusive right to run something until `expires_at`. Taking and
    # releasing it each run in one Firestore transaction (read, then write
    # only if the document is unchanged), so two holders never both win.
    # ------------------------------------------------------------------

    def _in_transaction[T](self, steps_of: Callable[[Any], _Steps[T]]) -> Any:
        """
        Run the steps built by `steps_of(transaction)` in a Firestore
        transaction, through the SDK's `transactional` (sync) or
        `async_transactional` (async) decorator: the steps run again when the
        commit is aborted because a document read changed meanwhile.

        When every attempt was aborted (contention), the SDK raises a
        `ValueError` caused by `exceptions.Aborted`. It is logged here as a
        transient error (`_operation` does not log a `ValueError`, read as bad
        input) and re-raised unchanged, so the caller can retry later.

        Returns the result in sync mode, an awaitable of it in async mode, so
        an operation generator can `yield` it like any other Firestore call.
        """
        transaction = self.client.transaction()

        if self.is_async:

            @firestore.async_transactional
            async def run_async(tx: Any) -> T:
                return await _run_async(steps_of(tx))

            async def run_async_logged() -> T:
                try:
                    return await run_async(transaction)
                except ValueError as e:
                    _log_if_contention(e)
                    raise

            return run_async_logged()

        @firestore.transactional
        def run_sync(tx: Any) -> T:
            return _run_sync(steps_of(tx))

        try:
            return run_sync(transaction)
        except ValueError as e:
            _log_if_contention(e)
            raise

    @staticmethod
    def _acquire_lease_steps(
        transaction: Any, doc_ref: Any, data: dict, now: datetime, reentrant: bool
    ) -> _Steps[bool]:
        snapshot = yield doc_ref.get(transaction=transaction)
        current = snapshot.to_dict() if snapshot.exists else None
        if current is not None and not _lease_expired(current, now):
            if not (reentrant and current.get("holder") == data["holder"]):
                return False
        transaction.set(doc_ref, data)
        return True

    @staticmethod
    def _release_lease_steps(transaction: Any, doc_ref: Any, holder: str) -> _Steps[bool]:
        snapshot = yield doc_ref.get(transaction=transaction)
        if not snapshot.exists or (snapshot.to_dict() or {}).get("holder") != holder:
            return False
        transaction.delete(doc_ref)
        return True

    @_operation("acquiring lease '{document_id}' in collection '{collection_name}'")
    def acquire_lease(
        self,
        collection_name: str,
        document_id: str,
        data: dict,
        now: datetime,
        reentrant: bool = False,
    ) -> Result[bool]:
        """
        Take the lease `collection_name/document_id` for `data["holder"]`,
        atomically (one transaction).

        The lease is taken, and its document replaced by `data`, when the
        document is absent or when its `expires_at` is at or before `now`
        (taken over). While it has not expired it is refused, nothing written,
        to any holder, including `data["holder"]` itself: two runs sharing a
        holder id (e.g. two deliveries of one message) stay exclusive. With
        `reentrant=True`, the holder already named in the document takes it
        again (e.g. to extend it) instead of being refused. A stored
        `expires_at` that cannot be read as an aware date counts as expired,
        so a damaged document never blocks the lease forever.

        Args:
            collection_name: Name of the collection
            document_id: Firestore document ID of the lease
            data: The lease document to store, with a non-empty `holder`
                string and an `expires_at` (aware datetime, or ISO 8601 string
                with an offset). Other fields are stored as given.
            now: The current moment (aware datetime), compared with the stored
                `expires_at`
            reentrant: True to let the current holder take it again before it
                expires (default False: refused)

        Returns:
            bool: True if the lease is now held by `data["holder"]`, False if
                it is held and not expired (see `reentrant`).

        Raises:
            ValueError: If an argument is invalid, or if the transaction kept
                being aborted by concurrent writes (the SDK's attempts exhausted)
        """
        _require_str("collection_name", collection_name)
        _require_str("document_id", document_id)
        _require_data(data)
        _require_str("data['holder']", data.get("holder"))
        if _parse_moment(data.get("expires_at")) is None:
            raise ValueError("data['expires_at'] must be an aware datetime or ISO 8601 string")
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ValueError("now must be an aware datetime")

        logger.info(f"Acquiring lease '{document_id}' in collection '{collection_name}'")

        doc_ref = self.client.collection(collection_name).document(document_id)
        acquired = yield self._in_transaction(
            lambda tx: self._acquire_lease_steps(tx, doc_ref, data, now, reentrant)
        )

        outcome = "acquired" if acquired else "busy (held, not expired)"
        logger.info(f"Lease '{document_id}' in collection '{collection_name}' {outcome}")
        return acquired

    @_operation("releasing lease '{document_id}' in collection '{collection_name}'")
    def release_lease(
        self, collection_name: str, document_id: str, holder: str
    ) -> Result[bool]:
        """
        Release the lease `collection_name/document_id` held by `holder`,
        atomically (one transaction): its document is deleted only if its
        holder is still `holder`. A lease taken over by another holder (after
        it expired) or already gone is left as it is.

        Args:
            collection_name: Name of the collection
            document_id: Firestore document ID of the lease
            holder: The holder that took the lease

        Returns:
            bool: True if the lease was deleted, False if it was absent or held
                by another holder (nothing written).

        Raises:
            ValueError: If an argument is invalid, or if the transaction kept
                being aborted by concurrent writes (the SDK's attempts exhausted)
        """
        _require_str("collection_name", collection_name)
        _require_str("document_id", document_id)
        _require_str("holder", holder)

        logger.info(f"Releasing lease '{document_id}' in collection '{collection_name}'")

        doc_ref = self.client.collection(collection_name).document(document_id)
        released = yield self._in_transaction(
            lambda tx: self._release_lease_steps(tx, doc_ref, holder)
        )

        outcome = "released" if released else "not held by this holder, left as it is"
        logger.info(f"Lease '{document_id}' in collection '{collection_name}' {outcome}")
        return released
