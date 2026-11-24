import functools
import inspect
import logging
from collections.abc import Callable, Iterator

from google.api_core import exceptions
from google.cloud import firestore

logger = logging.getLogger(__name__)

# Operators Firestore's `Query.where` accepts.
_ALLOWED_OPERATORS = frozenset(
    {"==", "!=", "<", "<=", ">", ">=", "in", "not-in", "array-contains", "array-contains-any"}
)

# Firestore's hard limit on the number of writes in a single batch commit.
_BATCH_WRITE_LIMIT = 500

_SUB_PATH = "'{parent_collection}/{parent_id}/{sub_collection}'"


def _chunked(items: list, size: int) -> Iterator[list]:
    """Yield successive `size`-sized slices of `items`."""
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _log_firestore_errors[**P, R](
    action: str,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """
    Log Firestore API errors raised by the decorated method, then re-raise them.

    `action` describes the operation and is formatted with the method's bound
    arguments, e.g. "creating document in collection '{collection_name}'".
    `ValueError`s (input validation) are re-raised without being logged.
    """

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        signature = inspect.signature(func)

        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                return func(*args, **kwargs)
            except ValueError:
                raise
            except Exception as e:
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
                description = action.format(**bound.arguments)

                if isinstance(e, exceptions.PermissionDenied):
                    message = "Permission denied %s. Check Firestore IAM permissions: %s"
                elif isinstance(e, exceptions.Unauthenticated):
                    message = "Authentication failed %s: %s"
                elif isinstance(e, exceptions.DeadlineExceeded):
                    message = "Timeout %s: %s"
                else:
                    message = "Unexpected error %s: %s"

                logger.error(message, description, e, exc_info=True)
                raise

        return wrapper

    return decorator


class FirestoreClient:
    """
    Thin wrapper around `google.cloud.firestore.Client`.

    This is the only place in the app that talks to the Firestore SDK; the
    rest of the code goes through this class so it can be mocked in tests.
    Collections are created implicitly when their first document is written
    (standard Firestore behavior).

    The underlying client is created lazily (only on first use) and can be
    injected, so importing or instantiating this class never opens a GCP
    connection and tests can pass a fake client.

    Errors from the Firestore API are logged and re-raised unchanged
    (`exceptions.PermissionDenied`, `Unauthenticated`, `DeadlineExceeded`, or
    any other `google.api_core` error). Invalid arguments raise `ValueError`.

    Example:
        client = FirestoreClient()
        company_id = client.create_document("companies", {"name": "Acme", "country": "FR"})
    """

    def __init__(self, client: firestore.Client | None = None):
        """
        Args:
            client: An already-constructed Firestore client (or a test double).
                If omitted, a real `google.cloud.firestore.Client` is created
                on first access via `self.client`, using Application Default
                Credentials (default project and database).
        """
        self._client = client

    @property
    def client(self) -> firestore.Client:
        """Lazily create (and cache) the underlying Firestore client on first use."""
        if self._client is None:
            logger.info("Initializing Firestore client (default ADC project/database)")
            self._client = firestore.Client()
        return self._client

    # ------------------------------------------------------------------
    # Top-level collections
    # ------------------------------------------------------------------

    @_log_firestore_errors("creating document in collection '{collection_name}'")
    def create_document(
        self, collection_name: str, data: dict, document_id: str | None = None
    ) -> str:
        """
        Create a new document in `collection_name`.

        Args:
            collection_name: Name of the collection (e.g. "companies")
            data: Document data (must be a non-empty dict)
            document_id: Optional document ID. Auto-generated if not provided.

        Returns:
            str: The document ID (provided or auto-generated).

        Raises:
            ValueError: If collection_name or data is invalid
            exceptions.AlreadyExists: If document_id is given and that document
                already exists (it is never overwritten)

        Example:
            company_id = client.create_document("companies", {"name": "Acme"})
            client.create_document("companies", {"name": "Globex"}, document_id="globex")
        """
        _require_str("collection_name", collection_name)
        _require_data(data)

        logger.info(f"Creating document in collection '{collection_name}'")

        collection_ref = self.client.collection(collection_name)
        if document_id:
            doc_ref = collection_ref.document(document_id)
            # `create()` raises AlreadyExists instead of overwriting.
            doc_ref.create(data)
        else:
            _, doc_ref = collection_ref.add(data)

        logger.info(
            f"Successfully created document with ID '{doc_ref.id}' "
            f"in collection '{collection_name}'"
        )
        return doc_ref.id

    @_log_firestore_errors("searching collection '{collection_name}'")
    def find_document(self, collection_name: str, params: dict) -> dict | None:
        """
        Find the first document in `collection_name` matching every field in
        `params` (AND logic, equality only).

        Args:
            collection_name: Name of the collection (e.g. "contacts")
            params: Non-empty dict of field-value pairs to match

        Returns:
            dict | None: The document data (including 'id'), or None if nothing matches.

        Raises:
            ValueError: If collection_name or params is invalid

        Example:
            contact = client.find_document("contacts", {"email": "jane@acme.com"})
        """
        _require_str("collection_name", collection_name)
        if not isinstance(params, dict):
            raise ValueError("params must be a dictionary")
        if not params:
            raise ValueError("params dictionary cannot be empty")

        logger.info(
            f"Searching for document in collection '{collection_name}' "
            f"on fields: {list(params)}"
        )

        query = self.client.collection(collection_name)
        for field, value in params.items():
            query = query.where(field, "==", value)

        for doc in query.limit(1).stream():
            logger.info(
                f"Found matching document with ID '{doc.id}' in collection '{collection_name}'"
            )
            return _with_id(doc)

        logger.info(
            f"No matching document found in collection '{collection_name}' "
            f"on fields: {list(params)}"
        )
        return None

    @_log_firestore_errors("listing collection '{collection_name}'")
    def find_documents(
        self, collection_name: str, params: dict | None = None
    ) -> list[dict]:
        """
        Find every document in `collection_name` matching every field in
        `params` (AND logic, equality only). With no (or empty) `params`,
        every document in the collection is returned.

        Args:
            collection_name: Name of the collection (e.g. "companies")
            params: Optional dict of field-value pairs to match

        Returns:
            list[dict]: Document data (including 'id') for every match, in no
                particular order.

        Raises:
            ValueError: If collection_name or params is invalid

        Example:
            french_companies = client.find_documents("companies", {"country": "FR"})
            all_campaigns = client.find_documents("campaigns")
        """
        _require_str("collection_name", collection_name)
        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be a dictionary or None")

        logger.info(
            f"Listing documents in collection '{collection_name}' "
            f"on fields: {list(params or {})}"
        )

        query = self.client.collection(collection_name)
        for field, value in (params or {}).items():
            query = query.where(field, "==", value)

        results = [_with_id(doc) for doc in query.stream()]

        logger.info(f"Found {len(results)} document(s) in collection '{collection_name}'")
        return results

    @_log_firestore_errors(
        "retrieving document '{document_id}' from collection '{collection_name}'"
    )
    def get_document(self, collection_name: str, document_id: str) -> dict | None:
        """
        Retrieve a document by ID.

        Args:
            collection_name: Name of the collection (e.g. "companies")
            document_id: Firestore document ID

        Returns:
            dict | None: The document data (including 'id'), or None if it doesn't exist.

        Raises:
            ValueError: If collection_name or document_id is invalid

        Example:
            company = client.get_document("companies", company_id)
        """
        _require_str("collection_name", collection_name)
        _require_str("document_id", document_id)

        logger.info(f"Retrieving document '{document_id}' from collection '{collection_name}'")

        doc = self.client.collection(collection_name).document(document_id).get()
        if not doc.exists:
            logger.info(f"Document '{document_id}' not found in collection '{collection_name}'")
            return None

        logger.info(
            f"Successfully retrieved document '{document_id}' from collection '{collection_name}'"
        )
        return _with_id(doc)

    @_log_firestore_errors(
        "batch-retrieving documents from collection '{collection_name}'"
    )
    def get_documents(
        self, collection_name: str, document_ids: list[str]
    ) -> dict[str, dict]:
        """
        Retrieve several documents by ID in a single round trip (`get_all`).

        Duplicate IDs are fetched once and blank IDs are skipped; callers that
        must reject blank IDs should validate before calling this.

        Args:
            collection_name: Name of the collection (e.g. "contacts")
            document_ids: Document IDs to fetch

        Returns:
            dict[str, dict]: `document_id -> document data (including 'id')`
                for every ID that exists. Missing IDs are absent from the result.

        Raises:
            ValueError: If collection_name or document_ids is invalid

        Example:
            contacts = client.get_documents("contacts", ["c1", "c2"])
            missing = [i for i in ["c1", "c2"] if i not in contacts]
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

        results = {
            snapshot.id: _with_id(snapshot)
            for snapshot in self.client.get_all(refs)
            if snapshot.exists
        }

        logger.info(
            f"Successfully batch-retrieved {len(results)}/{len(ids)} document(s) "
            f"from collection '{collection_name}'"
        )
        return results

    @_log_firestore_errors(
        "updating document '{document_id}' in collection '{collection_name}'"
    )
    def update_document(
        self, collection_name: str, document_id: str, data: dict
    ) -> bool:
        """
        Update fields of an existing document.

        Uses Firestore's `update()`: only the supplied top-level fields are
        overwritten and any fields not present in `data` are left untouched.
        A dict value replaces that whole map field (it is not deep-merged);
        use dotted keys (e.g. `{"address.city": "Paris"}`) to patch nested
        fields. The existence check and the write are atomic, so a missing
        document is never created.

        Args:
            collection_name: Name of the collection (e.g. "companies")
            document_id: Firestore document ID
            data: Non-empty dict of fields to update

        Returns:
            bool: True if the document existed and was updated, False if it
                doesn't exist (nothing is written).

        Raises:
            ValueError: If collection_name, document_id or data is invalid

        Example:
            client.update_document("companies", company_id, {"status": "qualified"})
        """
        _require_str("collection_name", collection_name)
        _require_str("document_id", document_id)
        _require_data(data)

        logger.info(f"Updating document '{document_id}' in collection '{collection_name}'")

        doc_ref = self.client.collection(collection_name).document(document_id)
        try:
            doc_ref.update(data)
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

    @_log_firestore_errors(
        "deleting document '{document_id}' from collection '{collection_name}'"
    )
    def delete_document(self, collection_name: str, document_id: str) -> bool:
        """
        Delete a document by ID.

        Args:
            collection_name: Name of the collection (e.g. "companies")
            document_id: Firestore document ID

        Returns:
            bool: True if the document was deleted, False if it didn't exist.

        Raises:
            ValueError: If collection_name or document_id is invalid

        Example:
            client.delete_document("companies", company_id)
        """
        _require_str("collection_name", collection_name)
        _require_str("document_id", document_id)

        logger.info(f"Deleting document '{document_id}' from collection '{collection_name}'")

        doc_ref = self.client.collection(collection_name).document(document_id)
        if not doc_ref.get().exists:
            logger.info(
                f"Document '{document_id}' not found in collection "
                f"'{collection_name}', nothing to delete"
            )
            return False

        doc_ref.delete()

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

    @_log_firestore_errors("during batch delete")
    def batch_delete(self, refs: list[firestore.DocumentReference]) -> int:
        """
        Delete a list of `DocumentReference`s with batched writes, chunked to
        at most `_BATCH_WRITE_LIMIT` (500) operations per commit.

        Deleting a reference that doesn't exist is a no-op in Firestore, so the
        returned count is the number of delete operations submitted, not a
        verified count of documents that existed.

        Args:
            refs: Document references to delete

        Returns:
            int: Number of delete operations submitted.

        Example:
            refs = [client.client.collection("contacts").document(i) for i in ids]
            client.batch_delete(refs)
        """
        if not refs:
            return 0

        deleted = 0
        for chunk in _chunked(refs, _BATCH_WRITE_LIMIT):
            batch = self.client.batch()
            for ref in chunk:
                batch.delete(ref)
            batch.commit()
            deleted += len(chunk)

        logger.info(f"Batch-deleted {deleted} document(s)")
        return deleted

    @_log_firestore_errors(
        "deleting matching documents from collection '{collection_name}'"
    )
    def delete_matching_documents(
        self, collection_name: str, params: dict, page_size: int = _BATCH_WRITE_LIMIT
    ) -> int:
        """
        Delete every document in `collection_name` matching every field in
        `params` (AND logic, equality only), one page at a time.

        Each page is fetched keys-only (`select([])`, no field data) and
        batch-deleted, and the query is repeated until it comes back empty, so
        at most one page of IDs is held in memory regardless of how many
        documents match.

        `params` must be non-empty and no value may be `None` or `""`: this
        refuses to wipe a whole collection unfiltered, or on an accidentally
        blank scoping value (e.g. a caller that forgot to set `campaign_id`).

        Args:
            collection_name: Name of the collection (e.g. "outreach_messages")
            params: Non-empty dict of non-blank field-value pairs to match
            page_size: Max documents fetched and deleted per round trip

        Returns:
            int: Total number of documents deleted.

        Raises:
            ValueError: If collection_name or params is invalid, empty or blank

        Example:
            client.delete_matching_documents("outreach_messages", {"campaign_id": campaign_id})
        """
        _require_str("collection_name", collection_name)
        if not params or any(value is None or value == "" for value in params.values()):
            raise ValueError(
                "params must be a non-empty dict of non-blank values — refuses "
                "to delete an entire collection unfiltered"
            )

        collection_ref = self.client.collection(collection_name)
        deleted = 0
        while True:
            query = collection_ref
            for field, value in params.items():
                query = query.where(field, "==", value)
            page = list(query.select([]).limit(page_size).stream())
            if not page:
                break
            deleted += self.batch_delete(
                [collection_ref.document(snapshot.id) for snapshot in page]
            )

        logger.info(
            f"Deleted {deleted} document(s) from collection '{collection_name}' "
            f"matching fields: {list(params)}"
        )
        return deleted

    def delete_subcollection(
        self, parent_collection: str, parent_id: str, sub_collection: str
    ) -> int:
        """
        Delete every document in `parent_collection/parent_id/sub_collection`
        with a batched delete.

        This loads every document ID in the subcollection into memory first,
        so use it only for subcollections known to stay small. For one that
        can grow without bound, use `recursive_delete_document` on the parent
        (with `count_subdocuments` beforehand if a count is needed).

        Args:
            parent_collection: Name of the top-level collection (e.g. "companies")
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection (e.g. "contacts")

        Returns:
            int: Number of documents deleted.

        Raises:
            ValueError: If any path part is invalid

        Example:
            client.delete_subcollection("companies", company_id, "contacts")
        """
        docs = self.find_subdocuments(parent_collection, parent_id, sub_collection)
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        return self.batch_delete([collection_ref.document(doc["id"]) for doc in docs])

    @_log_firestore_errors("counting subcollection " + _SUB_PATH)
    def count_subdocuments(
        self, parent_collection: str, parent_id: str, sub_collection: str
    ) -> int:
        """
        Count the documents in `parent_collection/parent_id/sub_collection`
        with a `count()` aggregation query: one round trip, no document data
        transferred.

        Args:
            parent_collection: Name of the top-level collection (e.g. "companies")
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection (e.g. "contacts")

        Returns:
            int: Number of documents currently in the subcollection.

        Raises:
            ValueError: If any path part is invalid

        Example:
            n = client.count_subdocuments("companies", company_id, "contacts")
        """
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        result = collection_ref.count().get()
        return int(result[0][0].value)

    @_log_firestore_errors(
        "during recursive delete of '{collection_name}/{document_id}'"
    )
    def recursive_delete_document(self, collection_name: str, document_id: str) -> int:
        """
        Delete a document and everything nested under it (every
        subcollection, recursively) with Firestore's `recursive_delete`, which
        streams the deletes without holding the tree in memory.

        Safe to call when the parent document itself has no data or doesn't
        exist; only its descendants (if any) are deleted.

        Args:
            collection_name: Name of the top-level collection (e.g. "companies")
            document_id: ID of the document to delete along with its subtree

        Returns:
            int: Total number of documents deleted (the parent, if it had
                data, plus every descendant). This total isn't broken down
                by subcollection; call `count_subdocuments` first if you need
                a per-subcollection count.

        Raises:
            ValueError: If collection_name or document_id is invalid

        Example:
            client.recursive_delete_document("companies", company_id)
        """
        _require_str("collection_name", collection_name)
        _require_str("document_id", document_id)

        doc_ref = self.client.collection(collection_name).document(document_id)
        total = self.client.recursive_delete(doc_ref)
        logger.info(
            f"Recursively deleted {total} document(s) under '{collection_name}/{document_id}'"
        )
        return total

    # ------------------------------------------------------------------
    # Subcollections
    #
    # Mirror the top-level methods, for documents nested under a parent
    # document (e.g. `companies/{company_id}/contacts/{contact_id}`). Each
    # takes the parent path (`parent_collection`, `parent_id`,
    # `sub_collection`) plus the same arguments as its top-level counterpart.
    # ------------------------------------------------------------------

    def _sub_collection_ref(
        self, parent_collection: str, parent_id: str, sub_collection: str
    ) -> firestore.CollectionReference:
        """Resolve `parent_collection/parent_id/sub_collection` to a collection
        reference, validating every path part."""
        _require_str("parent_collection", parent_collection)
        _require_str("parent_id", parent_id)
        _require_str("sub_collection", sub_collection)

        return (
            self.client.collection(parent_collection)
            .document(parent_id)
            .collection(sub_collection)
        )

    @_log_firestore_errors("creating document in subcollection " + _SUB_PATH)
    def create_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        data: dict,
        document_id: str | None = None,
    ) -> str:
        """
        Create a new document in `parent_collection/parent_id/sub_collection`.

        Args:
            parent_collection: Name of the top-level collection (e.g. "companies")
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection (e.g. "contacts")
            data: Document data (must be a non-empty dict)
            document_id: Optional document ID. Auto-generated if not provided.

        Returns:
            str: The document ID (provided or auto-generated).

        Raises:
            ValueError: If any path part or data is invalid
            exceptions.AlreadyExists: If document_id is given and that document
                already exists (it is never overwritten)

        Example:
            contact_id = client.create_subdocument(
                "companies", company_id, "contacts", {"name": "Jane Doe", "role": "CTO"}
            )
        """
        _require_data(data)
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        path = f"'{parent_collection}/{parent_id}/{sub_collection}'"

        logger.info(f"Creating document in subcollection {path}")

        if document_id:
            doc_ref = collection_ref.document(document_id)
            # `create()` raises AlreadyExists instead of overwriting.
            doc_ref.create(data)
        else:
            _, doc_ref = collection_ref.add(data)

        logger.info(f"Successfully created document with ID '{doc_ref.id}' in subcollection {path}")
        return doc_ref.id

    @_log_firestore_errors(
        "retrieving document '{document_id}' from subcollection " + _SUB_PATH
    )
    def get_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        document_id: str,
    ) -> dict | None:
        """
        Retrieve a document by ID from `parent_collection/parent_id/sub_collection`.

        Args:
            parent_collection: Name of the top-level collection (e.g. "companies")
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection (e.g. "contacts")
            document_id: Firestore document ID

        Returns:
            dict | None: The document data (including 'id'), or None if it doesn't exist.

        Raises:
            ValueError: If any path part is invalid

        Example:
            contact = client.get_subdocument("companies", company_id, "contacts", contact_id)
        """
        _require_str("document_id", document_id)
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        path = f"'{parent_collection}/{parent_id}/{sub_collection}'"

        logger.info(f"Retrieving document '{document_id}' from subcollection {path}")

        doc = collection_ref.document(document_id).get()
        if not doc.exists:
            logger.info(f"Document '{document_id}' not found in subcollection {path}")
            return None

        logger.info(f"Successfully retrieved document '{document_id}' from subcollection {path}")
        return _with_id(doc)

    @_log_firestore_errors("listing subcollection " + _SUB_PATH)
    def find_subdocuments(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        params: dict | None = None,
    ) -> list[dict]:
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
            parent_collection: Name of the top-level collection (e.g. "companies")
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection (e.g. "contacts")
            params: Optional dict of field filters (plain values or
                `(operator, value)` pairs)

        Returns:
            list[dict]: Document data (including 'id') for every match, in no
                particular order.

        Raises:
            ValueError: If any path part or params is invalid, or an
                unsupported operator is used

        Example:
            decision_makers = client.find_subdocuments(
                "companies", company_id, "contacts", {"is_decision_maker": True}
            )

            # Range filter: contacts added in July 2026.
            july_contacts = client.find_subdocuments(
                "companies",
                company_id,
                "contacts",
                {"created_at": [(">=", "2026-07-01"), ("<=", "2026-07-31T23:59:59")]},
            )
        """
        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be a dictionary or None")

        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        path = f"'{parent_collection}/{parent_id}/{sub_collection}'"

        logger.info(f"Listing documents in subcollection {path} on fields: {list(params or {})}")

        # Validate every param before building the query, so a malformed param
        # never produces a partially built (and misleading) query.
        for field, value in (params or {}).items():
            if not isinstance(value, (list, tuple)):
                continue
            for pair in value:
                if (
                    not isinstance(pair, (list, tuple))
                    or len(pair) != 2
                    or pair[0] not in _ALLOWED_OPERATORS
                ):
                    raise ValueError(
                        f"params[{field}] must be a list of (operator, value) pairs"
                    )

        query = collection_ref
        for field, value in (params or {}).items():
            if isinstance(value, (list, tuple)):
                for operator, operand in value:
                    query = query.where(field, operator, operand)
            else:
                query = query.where(field, "==", value)

        results = [_with_id(doc) for doc in query.stream()]

        logger.info(f"Found {len(results)} document(s) in subcollection {path}")
        return results

    @_log_firestore_errors(
        "updating document '{document_id}' in subcollection " + _SUB_PATH
    )
    def update_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        document_id: str,
        data: dict,
    ) -> bool:
        """
        Update fields of an existing document in
        `parent_collection/parent_id/sub_collection` (uses `update()`, same
        semantics as `update_document`).

        Args:
            parent_collection: Name of the top-level collection (e.g. "companies")
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection (e.g. "contacts")
            document_id: Firestore document ID
            data: Non-empty dict of fields to update

        Returns:
            bool: True if the document existed and was updated, False if it
                doesn't exist (nothing is written).

        Raises:
            ValueError: If any path part or data is invalid

        Example:
            client.update_subdocument(
                "companies", company_id, "contacts", contact_id, {"status": "contacted"}
            )
        """
        _require_str("document_id", document_id)
        _require_data(data)
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        path = f"'{parent_collection}/{parent_id}/{sub_collection}'"

        logger.info(f"Updating document '{document_id}' in subcollection {path}")

        try:
            collection_ref.document(document_id).update(data)
        except exceptions.NotFound:
            logger.info(
                f"Document '{document_id}' not found in subcollection {path}, nothing to update"
            )
            return False

        logger.info(f"Successfully updated document '{document_id}' in subcollection {path}")
        return True

    @_log_firestore_errors(
        "deleting document '{document_id}' from subcollection " + _SUB_PATH
    )
    def delete_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        document_id: str,
    ) -> bool:
        """
        Delete a document by ID from `parent_collection/parent_id/sub_collection`.

        Args:
            parent_collection: Name of the top-level collection (e.g. "companies")
            parent_id: ID of the parent document
            sub_collection: Name of the subcollection (e.g. "contacts")
            document_id: Firestore document ID

        Returns:
            bool: True if the document was deleted, False if it didn't exist.

        Raises:
            ValueError: If any path part is invalid

        Example:
            client.delete_subdocument("companies", company_id, "contacts", contact_id)
        """
        _require_str("document_id", document_id)
        collection_ref = self._sub_collection_ref(parent_collection, parent_id, sub_collection)
        path = f"'{parent_collection}/{parent_id}/{sub_collection}'"

        logger.info(f"Deleting document '{document_id}' from subcollection {path}")

        doc_ref = collection_ref.document(document_id)
        if not doc_ref.get().exists:
            logger.info(
                f"Document '{document_id}' not found in subcollection {path}, nothing to delete"
            )
            return False

        doc_ref.delete()

        logger.info(f"Successfully deleted document '{document_id}' from subcollection {path}")
        return True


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


def _with_id(snapshot: firestore.DocumentSnapshot) -> dict:
    """Return a snapshot's data with its document ID added under 'id'."""
    data = snapshot.to_dict() or {}
    data["id"] = snapshot.id
    return data
