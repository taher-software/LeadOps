import logging
from google.api_core import exceptions
from google.cloud import firestore

logger = logging.getLogger(__name__)

# Operators Firestore's `Query.where` accepts.
_ALLOWED_OPERATORS = frozenset(
    {"==", "!=", "<", "<=", ">", ">=", "in", "not-in", "array-contains", "array-contains-any"}
)

def _chunked(items: list, size: int):
    """Yield successive `size`-sized slices of `items`."""
    for i in range(0, len(items), size):
        yield items[i : i + size]

# Firestore's hard limit on the number of writes in a single batch commit.
_BATCH_WRITE_LIMIT = 500

class FirestoreClient:
    """
    Firestore client for creating collections and documents.

    Follows the same pattern as CloudTask and PubSubInteraction classes.
    Collections are created implicitly when first document is added (standard Firestore behavior).

    The underlying `google.cloud.firestore.Client` connection is created lazily
    (only on first use) and can be injected — this keeps importing/instantiating
    this class free of any import-time GCP connection, and lets tests substitute
    a fake client.

    Example:
        # Create a client (lazily connects to Firestore via ADC on first use)
        client = FirestoreClient()

        # Create a document with auto-generated ID
        doc_id = client.create_document("users", {"name": "John", "email": "john@example.com"})
        print(f"Created document with ID: {doc_id}")
    """

    def __init__(self, client=None):
        """
        Initialize the Firestore client wrapper.

        Args:
            client: An already-constructed Firestore client (or a test double)
                to use. If not provided, a real `google.cloud.firestore.Client`
                is created lazily on first access via `self.client`, using the
                default Application Default Credentials (mirrors the previous
                `get_db()` behavior — no project/database is forced).
        """
        self._client = client

    @property
    def client(self):
        """Lazily create (and cache) the underlying Firestore client on first use."""
        if self._client is None:
            

            logger.info("Initializing Firestore client (default ADC project/database)")
            self._client = firestore.Client()
        return self._client

    def create_document(
        self, collection_name: str, data: dict, document_id: str = None
    ) -> str:
        """
        Create a new document in the specified collection.

        Collections are created implicitly if they don't exist (standard Firestore behavior).

        Args:
            collection_name: Name of the collection (e.g., "users", "orders")
            data: Dictionary containing document data
            document_id: Optional document ID. Auto-generated if not provided.

        Returns:
            str: Document ID (provided or auto-generated)

        Raises:
            ValueError: If collection_name or data is invalid
            exceptions.AlreadyExists: If document_id is given and that document
                already exists (it is never overwritten)
            exceptions.PermissionDenied: If credentials lack write permissions
            exceptions.DeadlineExceeded: If operation times out
            Exception: On other Firestore API errors

        Example:
            doc_id = client.create_document("users", {"name": "Alice", "age": 30})
            doc_id = client.create_document("users", {"name": "Bob"}, document_id="bob-123")
        """
        # Validate inputs
        if not collection_name or not isinstance(collection_name, str):
            raise ValueError("collection_name must be a non-empty string")

        if not isinstance(data, dict):
            raise ValueError("data must be a dictionary")

        if not data:
            raise ValueError("data dictionary cannot be empty")

        try:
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

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when creating document in collection '{collection_name}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when creating document in collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when creating document in collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error creating document in collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

    def find_document(self, collection_name: str, params: dict) -> dict | None:
        """
        Find the first document in a collection that matches all provided parameters.

        Uses AND logic - the document must match ALL provided parameters.
        Returns the first matching document found, or None if no matches.

        Args:
            collection_name: Name of the collection to search (e.g., "users", "orders")
            params: Dictionary of field-value pairs to match (e.g., {"email": "john@example.com", "status": "active"})

        Returns:
            dict | None: Document data including 'id' field if found, None if no match

        Raises:
            ValueError: If collection_name or params is invalid
            exceptions.PermissionDenied: If credentials lack read permissions
            exceptions.DeadlineExceeded: If operation times out
            Exception: On other Firestore API errors

        Example:
            # Find user by email
            doc = client.find_document("users", {"email": "alice@example.com"})
            if doc:
                print(f"Found user: {doc['name']} with ID: {doc['id']}")
            else:
                print("No user found")

            # Find order by customer and status
            order = client.find_document("orders", {"customer_id": "123", "status": "pending"})
        """
        # Validate inputs
        if not collection_name or not isinstance(collection_name, str):
            raise ValueError("collection_name must be a non-empty string")

        if not isinstance(params, dict):
            raise ValueError("params must be a dictionary")

        if not params:
            raise ValueError("params dictionary cannot be empty")

        try:
            logger.info(
                f"Searching for document in collection '{collection_name}' "
                f"on fields: {list(params)}"
            )

            # Get collection reference
            collection_ref = self.client.collection(collection_name)

            # Build query with AND logic (all params must match)
            query = collection_ref
            for field, value in params.items():
                query = query.where(field, "==", value)

            # Execute query and get first result
            docs = query.limit(1).stream()

            # Get the first document if it exists
            for doc in docs:
                doc_data = doc.to_dict()
                doc_data["id"] = doc.id  # Include document ID in result

                logger.info(
                    f"Found matching document with ID '{doc.id}' in collection '{collection_name}'"
                )
                return doc_data

            # No matching document found
            logger.info(
                f"No matching document found in collection '{collection_name}' "
                f"on fields: {list(params)}"
            )
            return None

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when searching collection '{collection_name}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when searching collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when searching collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error searching collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

    def find_documents(
        self, collection_name: str, params: dict | None = None
    ) -> list[dict]:
        """
        Find every document in a collection that matches all provided parameters.

        Uses AND logic - a document must match ALL provided parameters to be
        included. With no (or empty) `params`, every document in the collection
        is returned. Backs the `list_*` endpoints (e.g. listing all users /
        UAPs / production lines / workstations scoped to a namespace).

        Args:
            collection_name: Name of the collection to search (e.g., "users", "orders")
            params: Optional dictionary of field-value pairs to match
                (e.g., {"namespace_id": "abc"}). If omitted, returns all documents.

        Returns:
            list[dict]: Document data (including 'id') for every match, in no
                particular order.

        Raises:
            ValueError: If collection_name is invalid
            exceptions.PermissionDenied: If credentials lack read permissions
            exceptions.DeadlineExceeded: If operation times out
            Exception: On other Firestore API errors

        Example:
            # All users in a namespace
            users = client.find_documents("users", {"namespace_id": "abc"})

            # Every document in a collection
            all_orders = client.find_documents("orders")
        """
        # Validate inputs
        if not collection_name or not isinstance(collection_name, str):
            raise ValueError("collection_name must be a non-empty string")

        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be a dictionary or None")

        try:
            logger.info(
                f"Listing documents in collection '{collection_name}' "
                f"on fields: {list(params or {})}"
            )

            query = self.client.collection(collection_name)
            for field, value in (params or {}).items():
                query = query.where(field, "==", value)

            results = []
            for doc in query.stream():
                doc_data = doc.to_dict()
                doc_data["id"] = doc.id
                results.append(doc_data)

            logger.info(
                f"Found {len(results)} document(s) in collection '{collection_name}'"
            )
            return results

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when listing collection '{collection_name}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when listing collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when listing collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error listing collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

    def get_document(self, collection_name: str, document_id: str) -> dict | None:
        """
        Retrieve a document by its ID from a specific collection.

        Args:
            collection_name: Name of the collection (e.g., "users", "orders")
            document_id: Firestore document ID to retrieve

        Returns:
            dict | None: Document data including 'id' field if found, None if document doesn't exist

        Raises:
            ValueError: If collection_name or document_id is invalid
            exceptions.PermissionDenied: If credentials lack read permissions
            exceptions.DeadlineExceeded: If operation times out
            Exception: On other Firestore API errors

        Example:
            # Get document by ID
            doc = client.get_document("users", "abc123xyz")
            if doc:
                print(f"User name: {doc['name']}")
                print(f"User email: {doc['email']}")
            else:
                print("Document not found")
        """
        # Validate inputs
        if not collection_name or not isinstance(collection_name, str):
            raise ValueError("collection_name must be a non-empty string")

        if not document_id or not isinstance(document_id, str):
            raise ValueError("document_id must be a non-empty string")

        try:
            logger.info(
                f"Retrieving document '{document_id}' from collection '{collection_name}'"
            )

            # Get document reference
            doc_ref = self.client.collection(collection_name).document(document_id)

            # Get document snapshot
            doc = doc_ref.get()

            # Check if document exists
            if not doc.exists:
                logger.info(
                    f"Document '{document_id}' not found in collection '{collection_name}'"
                )
                return None

            # Convert document to dictionary and include ID
            doc_data = doc.to_dict()
            doc_data["id"] = doc.id

            logger.info(
                f"Successfully retrieved document '{document_id}' from collection '{collection_name}'"
            )

            return doc_data

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when retrieving document '{document_id}' from collection '{collection_name}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when retrieving document '{document_id}' from collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when retrieving document '{document_id}' from collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error retrieving document '{document_id}' from collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

    def get_documents(
        self, collection_name: str, document_ids: list[str]
    ) -> dict[str, dict]:
        """
        Batch-retrieve several documents by id from a collection in a single
        round-trip (uses the underlying client's `get_all`).

        Args:
            collection_name: Name of the collection (e.g., "users")
            document_ids: List of document ids to fetch. Duplicates and blanks
                are tolerated (blanks are simply skipped — callers that need
                to reject blank ids should validate before calling this).

        Returns:
            dict[str, dict]: Mapping of `document_id -> document data
                (including 'id')` for every id that exists. Ids that don't
                exist (or were blank) are simply absent from the result — the
                caller decides how to react to a missing id.

        Raises:
            ValueError: If collection_name is invalid
            exceptions.PermissionDenied: If credentials lack read permissions
            exceptions.DeadlineExceeded: If operation times out
            Exception: On other Firestore API errors

        Example:
            users_by_id = client.get_documents("users", ["id1", "id2", "id1"])
            missing = [i for i in ["id1", "id2"] if i not in users_by_id]
        """
        if not collection_name or not isinstance(collection_name, str):
            raise ValueError("collection_name must be a non-empty string")

        if not isinstance(document_ids, list):
            raise ValueError("document_ids must be a list")

        # De-dupe while preserving no particular order requirement, skip blanks.
        ids = sorted({doc_id for doc_id in document_ids if doc_id})
        if not ids:
            return {}

        try:
            logger.info(
                f"Batch-retrieving {len(ids)} document(s) from collection '{collection_name}'"
            )

            collection_ref = self.client.collection(collection_name)
            refs = [collection_ref.document(doc_id) for doc_id in ids]

            results: dict[str, dict] = {}
            for snapshot in self.client.get_all(refs):
                if snapshot.exists:
                    doc_data = snapshot.to_dict() or {}
                    doc_data["id"] = snapshot.id
                    results[snapshot.id] = doc_data

            logger.info(
                f"Successfully batch-retrieved {len(results)}/{len(ids)} document(s) "
                f"from collection '{collection_name}'"
            )
            return results

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when batch-retrieving documents from collection "
                f"'{collection_name}'. Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when batch-retrieving documents from collection "
                f"'{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when batch-retrieving documents from collection "
                f"'{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error batch-retrieving documents from collection "
                f"'{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

    def update_document(
        self, collection_name: str, document_id: str, data: dict
    ) -> bool:
        """
        Update fields of an existing document.

        Uses Firestore's ``update()``: only the supplied top-level fields are
        overwritten and any fields not present in ``data`` are left untouched.
        A dict value replaces that whole map field (it is not deep-merged);
        use dotted keys (e.g. ``{"address.city": "Paris"}``) to patch nested
        fields. The existence check and the write are atomic, so a missing
        document is never created.

        Args:
            collection_name: Name of the collection (e.g., "users", "orders")
            document_id: Firestore document ID to update
            data: Dictionary of field-value pairs to merge into the document

        Returns:
            bool: True if the document existed and was updated, False if no
                document with ``document_id`` exists (nothing is written).

        Raises:
            ValueError: If collection_name, document_id or data is invalid
            exceptions.PermissionDenied: If credentials lack write permissions
            exceptions.DeadlineExceeded: If operation times out
            Exception: On other Firestore API errors

        Example:
            updated = client.update_document("users", "abc123", {"name": "Alice"})
            if updated:
                print("Document updated")
            else:
                print("Document not found")
        """
        # Validate inputs
        if not collection_name or not isinstance(collection_name, str):
            raise ValueError("collection_name must be a non-empty string")

        if not document_id or not isinstance(document_id, str):
            raise ValueError("document_id must be a non-empty string")

        if not isinstance(data, dict):
            raise ValueError("data must be a dictionary")

        if not data:
            raise ValueError("data dictionary cannot be empty")

        try:
            logger.info(
                f"Updating document '{document_id}' in collection '{collection_name}'"
            )

            doc_ref = self.client.collection(collection_name).document(document_id)

            # `update()` fails atomically with NotFound if the document doesn't
            # exist, so a concurrently deleted doc is never recreated.
            try:
                doc_ref.update(data)
            except exceptions.NotFound:
                logger.info(
                    f"Document '{document_id}' not found in collection "
                    f"'{collection_name}', nothing to update"
                )
                return False

            logger.info(
                f"Successfully updated document '{document_id}' in collection "
                f"'{collection_name}'"
            )

            return True

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when updating document '{document_id}' in collection '{collection_name}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when updating document '{document_id}' in collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when updating document '{document_id}' in collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error updating document '{document_id}' in collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

    def delete_document(self, collection_name: str, document_id: str) -> bool:
        """
        Delete a document by its ID from a specific collection.

        Args:
            collection_name: Name of the collection (e.g., "users", "orders")
            document_id: Firestore document ID to delete

        Returns:
            bool: True if document was deleted, False if document didn't exist

        Raises:
            ValueError: If collection_name or document_id is invalid
            exceptions.PermissionDenied: If credentials lack delete permissions
            exceptions.DeadlineExceeded: If operation times out
            Exception: On other Firestore API errors

        Example:
            # Delete document by ID
            deleted = client.delete_document("users", "abc123xyz")
            if deleted:
                print("Document deleted successfully")
            else:
                print("Document not found")
        """
        # Validate inputs
        if not collection_name or not isinstance(collection_name, str):
            raise ValueError("collection_name must be a non-empty string")

        if not document_id or not isinstance(document_id, str):
            raise ValueError("document_id must be a non-empty string")

        try:
            logger.info(
                f"Deleting document '{document_id}' from collection '{collection_name}'"
            )

            # Get document reference
            doc_ref = self.client.collection(collection_name).document(document_id)

            # Check if document exists before deleting
            doc = doc_ref.get()
            if not doc.exists:
                logger.info(
                    f"Document '{document_id}' not found in collection '{collection_name}', nothing to delete"
                )
                return False

            # Delete the document
            doc_ref.delete()

            logger.info(
                f"Successfully deleted document '{document_id}' from collection '{collection_name}'"
            )

            return True

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when deleting document '{document_id}' from collection '{collection_name}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when deleting document '{document_id}' from collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when deleting document '{document_id}' from collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error deleting document '{document_id}' from collection '{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

    # ------------------------------------------------------------------
    # Batch delete support.
    #
    # Generic helpers on top of Firestore's `WriteBatch`, used by cleanup
    # endpoints that must remove many documents at once (e.g. wiping every
    # doc owned by a tenant) without a per-document round-trip. Chunked to
    # Firestore's hard limit of 500 operations per batch commit.
    # ------------------------------------------------------------------

    def batch_delete(self, refs: list) -> int:
        """
        Delete a list of `DocumentReference`s using Firestore's batched
        writes, chunked into groups of at most `_BATCH_WRITE_LIMIT` (500,
        Firestore's hard cap per batch commit).

        Deleting a reference that doesn't exist is a no-op in Firestore (no
        error), so the returned count is the number of delete operations
        submitted, not a verified "existed and was removed" count.

        Args:
            refs: List of `DocumentReference` (or a test double with the
                same `.delete(ref)`/`.commit()`-compatible surface via
                `self.client.batch()`) to delete.

        Returns:
            int: Number of delete operations submitted.

        Raises:
            exceptions.PermissionDenied: If credentials lack delete permissions
            exceptions.DeadlineExceeded: If a batch commit times out
            Exception: On other Firestore API errors

        Example:
            refs = [client.client.collection("Users").document(uid) for uid in ids]
            deleted = client.batch_delete(refs)
        """
        if not refs:
            return 0

        try:
            deleted = 0
            for chunk in _chunked(refs, _BATCH_WRITE_LIMIT):
                batch = self.client.batch()
                for ref in chunk:
                    batch.delete(ref)
                batch.commit()
                deleted += len(chunk)

            logger.info(f"Batch-deleted {deleted} document(s)")
            return deleted

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied during batch delete: {str(e)}", exc_info=True
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed during batch delete: {str(e)}", exc_info=True
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(f"Timeout during batch delete: {str(e)}", exc_info=True)
            raise

        except Exception as e:
            logger.error(f"Unexpected error during batch delete: {str(e)}", exc_info=True)
            raise

    def delete_matching_documents(
        self, collection_name: str, params: dict, page_size: int = _BATCH_WRITE_LIMIT
    ) -> int:
        """
        Delete every document in `collection_name` matching `params` (AND
        logic, equality only), without ever loading more than one page of
        documents into memory at a time.

        Pages **keys-only** (`.select([])` — no field data transferred, just
        document ids) in chunks of `page_size` (Firestore's own batch-write
        cap, 500, by default), batch-deletes each page via `batch_delete`,
        and repeats the same filtered query until it comes back empty (each
        deleted page removes those docs from the next page's result, so the
        loop naturally drains the match set). Safe for a collection with an
        unbounded number of matches, e.g. every `Users` doc in a large
        tenant — this never holds more than one page's worth of ids at once.

        `params` is required, non-empty, and every value must be non-blank
        (`None`/`""` rejected): this method refuses to delete an entire
        shared collection unfiltered, or on an accidentally-blank scoping
        value (e.g. a caller that forgot to set `namespace_id`).

        Args:
            collection_name: Name of the collection (e.g. "Users")
            params: Non-empty dict of field-value pairs (equality only)
                every deleted document must match; no value may be `None`
                or `""`.
            page_size: Max documents fetched/deleted per round trip
                (defaults to Firestore's 500-op batch-write cap).

        Returns:
            int: Total number of documents deleted.

        Raises:
            ValueError: If collection_name or params is invalid/empty/blank
            Exception: On Firestore API errors (see `batch_delete`)

        Example:
            deleted = client.delete_matching_documents("Users", {"namespace_id": ns_id})
        """
        if not collection_name or not isinstance(collection_name, str):
            raise ValueError("collection_name must be a non-empty string")

        if not params or any(value is None or value == "" for value in params.values()):
            raise ValueError(
                "params must be a non-empty dict of non-blank values — refuses "
                "to delete an entire shared collection unfiltered"
            )

        try:
            collection_ref = self.client.collection(collection_name)
            deleted = 0
            while True:
                query = collection_ref
                for field, value in params.items():
                    query = query.where(field, "==", value)
                page = list(query.select([]).limit(page_size).stream())
                if not page:
                    break
                refs = [collection_ref.document(snapshot.id) for snapshot in page]
                deleted += self.batch_delete(refs)

            logger.info(
                f"Deleted {deleted} document(s) from collection '{collection_name}' "
                f"matching fields: {list(params)}"
            )
            return deleted

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied deleting matching documents from collection "
                f"'{collection_name}'. Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed deleting matching documents from collection "
                f"'{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout deleting matching documents from collection "
                f"'{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error deleting matching documents from collection "
                f"'{collection_name}': {str(e)}",
                exc_info=True,
            )
            raise

    def delete_subcollection(
        self, parent_collection: str, parent_id: str, sub_collection: str
    ) -> int:
        """
        Delete every document in `parent_collection/parent_id/sub_collection`
        using a batched delete. Already scoped by construction (the whole
        subcollection lives under one parent document), so no extra params
        are needed.

        Loads the whole subcollection's ids into memory first (via
        `find_subdocuments`), so it's only appropriate for a subcollection
        known to stay small. A subcollection that can grow unbounded (e.g. a
        tenant's downtime tickets) should go through
        `recursive_delete_document` instead, pairing it with
        `count_subdocuments` if a precise count is needed.

        Args:
            parent_collection: Name of the top-level collection (e.g. "down_time")
            parent_id: Id of the parent document (e.g. a namespace/ticket id)
            sub_collection: Name of the subcollection (e.g. "issues")

        Returns:
            int: Number of documents deleted.

        Raises:
            ValueError: If any path part is invalid
            Exception: On Firestore API errors (see `find_subdocuments` / `batch_delete`)

        Example:
            deleted = client.delete_subcollection("down_time", down_time_id, "issues")
        """
        docs = self.find_subdocuments(parent_collection, parent_id, sub_collection)
        collection_ref = self._sub_collection_ref(
            parent_collection, parent_id, sub_collection
        )
        refs = [collection_ref.document(doc["id"]) for doc in docs]
        return self.batch_delete(refs)

    def count_subdocuments(
        self, parent_collection: str, parent_id: str, sub_collection: str
    ) -> int:
        """
        Count documents in `parent_collection/parent_id/sub_collection`
        without loading them, via Firestore's `count()` aggregation query —
        a single round trip that returns just a number, no document data
        transferred. Used ahead of `recursive_delete_document` so a cleanup
        can report an accurate per-subcollection count without a separate
        full listing (which `recursive_delete` itself doesn't provide,
        since its own return value is an undifferentiated total across the
        whole deleted subtree).

        Args:
            parent_collection: Name of the top-level collection (e.g. "down_time")
            parent_id: Id of the parent document (e.g. a namespace id)
            sub_collection: Name of the subcollection (e.g. "issues")

        Returns:
            int: Number of documents currently in the subcollection.

        Raises:
            ValueError: If any path part is invalid
            Exception: On Firestore API errors

        Example:
            n = client.count_subdocuments("down_time", namespace_id, "issues")
        """
        try:
            collection_ref = self._sub_collection_ref(
                parent_collection, parent_id, sub_collection
            )
            result = collection_ref.count().get()
            return int(result[0][0].value)

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied counting subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed counting subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout counting subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error counting subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

    def recursive_delete_document(self, collection_name: str, document_id: str) -> int:
        """
        Delete a document and everything nested under it — every
        subcollection, recursively — via Firestore's own `recursive_delete`,
        which streams and deletes server-side without this process ever
        holding the tree in memory. Use this instead of a manual
        "list-then-batch-delete" pass whenever a document may own an
        unbounded number of descendants (e.g. a tenant's downtime tickets
        under `down_time/{namespace_id}/issues`).

        Deleting a reference with no data of its own (only descendants, or
        nothing at all) is a no-op that costs nothing extra — safe to call
        even when the parent doc itself may not exist.

        Args:
            collection_name: Name of the top-level collection (e.g. "down_time")
            document_id: Id of the document to delete, along with its subtree

        Returns:
            int: Total number of documents Firestore reports deleted (the
                parent doc, if it had data, plus every descendant). This
                total does not break down by subcollection — callers that
                need a specific subcollection's count should get it via
                `count_subdocuments` *before* calling this.

        Raises:
            ValueError: If collection_name or document_id is invalid
            exceptions.PermissionDenied: If credentials lack delete permissions
            exceptions.DeadlineExceeded: If the operation times out
            Exception: On other Firestore API errors

        Example:
            deleted = client.recursive_delete_document("down_time", namespace_id)
        """
        if not collection_name or not isinstance(collection_name, str):
            raise ValueError("collection_name must be a non-empty string")

        if not document_id or not isinstance(document_id, str):
            raise ValueError("document_id must be a non-empty string")

        try:
            doc_ref = self.client.collection(collection_name).document(document_id)
            total = self.client.recursive_delete(doc_ref)
            logger.info(
                f"Recursively deleted {total} document(s) under "
                f"'{collection_name}/{document_id}'"
            )
            return total

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied during recursive delete of "
                f"'{collection_name}/{document_id}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed during recursive delete of "
                f"'{collection_name}/{document_id}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout during recursive delete of "
                f"'{collection_name}/{document_id}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error during recursive delete of "
                f"'{collection_name}/{document_id}': {str(e)}",
                exc_info=True,
            )
            raise

    # ------------------------------------------------------------------
    # Subcollection support.
    #
    # Mirrors the top-level methods above, but operates on a document's
    # subcollection (e.g. `down_time/{namespace_id}/issues/{issue_id}`).
    # Each method takes the parent path parts (`parent_collection`,
    # `parent_id`, `sub_collection`) plus the same arguments as its
    # top-level counterpart.
    # ------------------------------------------------------------------

    def _sub_collection_ref(
        self, parent_collection: str, parent_id: str, sub_collection: str
    ):
        """Resolve `parent_collection/parent_id/sub_collection` to a
        Firestore collection reference, validating every path part."""
        if not parent_collection or not isinstance(parent_collection, str):
            raise ValueError("parent_collection must be a non-empty string")

        if not parent_id or not isinstance(parent_id, str):
            raise ValueError("parent_id must be a non-empty string")

        if not sub_collection or not isinstance(sub_collection, str):
            raise ValueError("sub_collection must be a non-empty string")

        return (
            self.client.collection(parent_collection)
            .document(parent_id)
            .collection(sub_collection)
        )

    def create_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        data: dict,
        document_id: str = None,
    ) -> str:
        """
        Create a new document in `parent_collection/parent_id/sub_collection`.

        Args:
            parent_collection: Name of the top-level collection (e.g. "down_time")
            parent_id: Id of the parent document (e.g. a namespace id)
            sub_collection: Name of the subcollection (e.g. "issues")
            data: Dictionary containing document data
            document_id: Optional document ID. Auto-generated if not provided.

        Returns:
            str: Document ID (provided or auto-generated)

        Raises:
            ValueError: If any path part or data is invalid
            exceptions.AlreadyExists: If document_id is given and that document
                already exists (it is never overwritten)
            Exception: On Firestore API errors (see top-level `create_document`)

        Example:
            issue_id = client.create_subdocument(
                "down_time", namespace_id, "issues", {"status": "pending"}
            )
        """
        if not isinstance(data, dict):
            raise ValueError("data must be a dictionary")

        if not data:
            raise ValueError("data dictionary cannot be empty")

        try:
            collection_ref = self._sub_collection_ref(
                parent_collection, parent_id, sub_collection
            )

            logger.info(
                f"Creating document in subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}'"
            )

            if document_id:
                doc_ref = collection_ref.document(document_id)
                # `create()` raises AlreadyExists instead of overwriting.
                doc_ref.create(data)
            else:
                _, doc_ref = collection_ref.add(data)

            logger.info(
                f"Successfully created document with ID '{doc_ref.id}' in "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}'"
            )

            return doc_ref.id

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when creating document in subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when creating document in subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when creating document in subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error creating document in subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

    def get_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        document_id: str,
    ) -> dict | None:
        """
        Retrieve a document by id from `parent_collection/parent_id/sub_collection`.

        Args:
            parent_collection: Name of the top-level collection (e.g. "down_time")
            parent_id: Id of the parent document (e.g. a namespace id)
            sub_collection: Name of the subcollection (e.g. "issues")
            document_id: Firestore document ID to retrieve

        Returns:
            dict | None: Document data including 'id' field if found, None if
                document doesn't exist

        Raises:
            ValueError: If any path part is invalid
            Exception: On Firestore API errors (see top-level `get_document`)

        Example:
            issue = client.get_subdocument("down_time", namespace_id, "issues", issue_id)
        """
        if not document_id or not isinstance(document_id, str):
            raise ValueError("document_id must be a non-empty string")

        try:
            collection_ref = self._sub_collection_ref(
                parent_collection, parent_id, sub_collection
            )

            logger.info(
                f"Retrieving document '{document_id}' from subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}'"
            )

            doc = collection_ref.document(document_id).get()

            if not doc.exists:
                logger.info(
                    f"Document '{document_id}' not found in subcollection "
                    f"'{parent_collection}/{parent_id}/{sub_collection}'"
                )
                return None

            doc_data = doc.to_dict()
            doc_data["id"] = doc.id

            logger.info(
                f"Successfully retrieved document '{document_id}' from "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}'"
            )

            return doc_data

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when retrieving document '{document_id}' from "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when retrieving document '{document_id}' "
                f"from subcollection '{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when retrieving document '{document_id}' from "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error retrieving document '{document_id}' from "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

    def find_subdocuments(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        params: dict | None = None,
    ) -> list[dict]:
        """
        Find every document in `parent_collection/parent_id/sub_collection`
        that matches all provided parameters (AND logic). With no (or empty)
        `params`, every document in the subcollection is returned.

        Each `params` value is either a plain value (equality, `==` — the
        original behavior) or a list/tuple of `(operator, value)` pairs
        applied to that field, e.g. for a `created_at` range. `operator` must
        be one of Firestore's allowed comparison operators: `==`, `!=`, `<`,
        `<=`, `>`, `>=`, `in`, `not-in`, `array-contains`, `array-contains-any`.
        Because a list/tuple value is interpreted as `(operator, value)`
        pairs, equality against an array-valued field must now be spelled out
        explicitly as `[("==", [...])]` — passing the raw list directly is no
        longer treated as an equality value (it would previously have been
        silently misinterpreted as a list of pairs).

        Args:
            parent_collection: Name of the top-level collection (e.g. "down_time")
            parent_id: Id of the parent document (e.g. a namespace id)
            sub_collection: Name of the subcollection (e.g. "issues")
            params: Optional dictionary of field-value pairs to match. A value
                may be a plain value (equality) or a list/tuple of
                `(operator, value)` pairs for range/other comparisons.

        Returns:
            list[dict]: Document data (including 'id') for every match, in no
                particular order.

        Raises:
            ValueError: If any path part or params is invalid, or an
                unsupported operator is used
            Exception: On Firestore API errors (see top-level `find_documents`)

        Example:
            open_issues = client.find_subdocuments(
                "down_time", namespace_id, "issues", {"status": "ongoing"}
            )

            # Range filter on created_at (list of (operator, value) pairs).
            july_issues = client.find_subdocuments(
                "down_time",
                namespace_id,
                "issues",
                {
                    "created_at": [
                        (">=", "2026-07-01"),
                        ("<=", "2026-07-31T23:59:59"),
                    ]
                },
            )
        """
        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be a dictionary or None")

        try:
            collection_ref = self._sub_collection_ref(
                parent_collection, parent_id, sub_collection
            )

            logger.info(
                f"Listing documents in subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}' "
                f"on fields: {list(params or {})}"
            )

            # Validate every param BEFORE building the query, so a malformed
            # param never causes a partially-built (and misleading) query.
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

            results = []
            for doc in query.stream():
                doc_data = doc.to_dict()
                doc_data["id"] = doc.id
                results.append(doc_data)

            logger.info(
                f"Found {len(results)} document(s) in subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}'"
            )
            return results

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when listing subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when listing subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when listing subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error listing subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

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
        semantics as top-level `update_document`).

        Args:
            parent_collection: Name of the top-level collection (e.g. "down_time")
            parent_id: Id of the parent document (e.g. a namespace id)
            sub_collection: Name of the subcollection (e.g. "issues")
            document_id: Firestore document ID to update
            data: Dictionary of field-value pairs to merge into the document

        Returns:
            bool: True if the document existed and was updated, False if no
                document with `document_id` exists (nothing is written).

        Raises:
            ValueError: If any path part or data is invalid
            Exception: On Firestore API errors (see top-level `update_document`)

        Example:
            updated = client.update_subdocument(
                "down_time", namespace_id, "issues", issue_id, {"status": "resolved"}
            )
        """
        if not document_id or not isinstance(document_id, str):
            raise ValueError("document_id must be a non-empty string")

        if not isinstance(data, dict):
            raise ValueError("data must be a dictionary")

        if not data:
            raise ValueError("data dictionary cannot be empty")

        try:
            collection_ref = self._sub_collection_ref(
                parent_collection, parent_id, sub_collection
            )

            logger.info(
                f"Updating document '{document_id}' in subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}'"
            )

            doc_ref = collection_ref.document(document_id)

            # `update()` fails atomically with NotFound if the document doesn't
            # exist, so a concurrently deleted doc is never recreated.
            try:
                doc_ref.update(data)
            except exceptions.NotFound:
                logger.info(
                    f"Document '{document_id}' not found in subcollection "
                    f"'{parent_collection}/{parent_id}/{sub_collection}', "
                    f"nothing to update"
                )
                return False

            logger.info(
                f"Successfully updated document '{document_id}' in "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}'"
            )

            return True

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when updating document '{document_id}' in "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when updating document '{document_id}' in "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when updating document '{document_id}' in "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error updating document '{document_id}' in "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

    def delete_subdocument(
        self,
        parent_collection: str,
        parent_id: str,
        sub_collection: str,
        document_id: str,
    ) -> bool:
        """
        Delete a document by id from `parent_collection/parent_id/sub_collection`.

        Args:
            parent_collection: Name of the top-level collection (e.g. "down_time")
            parent_id: Id of the parent document (e.g. a namespace id)
            sub_collection: Name of the subcollection (e.g. "issues")
            document_id: Firestore document ID to delete

        Returns:
            bool: True if document was deleted, False if document didn't exist

        Raises:
            ValueError: If any path part is invalid
            Exception: On Firestore API errors (see top-level `delete_document`)

        Example:
            deleted = client.delete_subdocument(
                "down_time", namespace_id, "issues", issue_id
            )
        """
        if not document_id or not isinstance(document_id, str):
            raise ValueError("document_id must be a non-empty string")

        try:
            collection_ref = self._sub_collection_ref(
                parent_collection, parent_id, sub_collection
            )

            logger.info(
                f"Deleting document '{document_id}' from subcollection "
                f"'{parent_collection}/{parent_id}/{sub_collection}'"
            )

            doc_ref = collection_ref.document(document_id)
            doc = doc_ref.get()
            if not doc.exists:
                logger.info(
                    f"Document '{document_id}' not found in subcollection "
                    f"'{parent_collection}/{parent_id}/{sub_collection}', "
                    f"nothing to delete"
                )
                return False

            doc_ref.delete()

            logger.info(
                f"Successfully deleted document '{document_id}' from "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}'"
            )

            return True

        except exceptions.PermissionDenied as e:
            logger.error(
                f"Permission denied when deleting document '{document_id}' from "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}'. "
                f"Check Firestore IAM permissions: {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.Unauthenticated as e:
            logger.error(
                f"Authentication failed when deleting document '{document_id}' from "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except exceptions.DeadlineExceeded as e:
            logger.error(
                f"Timeout when deleting document '{document_id}' from "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise

        except Exception as e:
            logger.error(
                f"Unexpected error deleting document '{document_id}' from "
                f"subcollection '{parent_collection}/{parent_id}/{sub_collection}': {str(e)}",
                exc_info=True,
            )
            raise
