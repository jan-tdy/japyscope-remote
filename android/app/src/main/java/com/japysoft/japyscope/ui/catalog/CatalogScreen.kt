package com.japysoft.japyscope.ui.catalog

import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.Edit
import androidx.compose.material.icons.filled.MoreVert
import androidx.compose.material.icons.filled.UploadFile
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Card
import androidx.compose.material3.Checkbox
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.ExtendedFloatingActionButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.ListItem
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.Catalog
import com.japysoft.japyscope.data.api.CatalogItem
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.data.enqueueAuthenticatedDownload
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** The server rejects CSV uploads over this size. */
private const val MAX_CSV_BYTES = 1_000_000

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun CatalogScreen(modifier: Modifier = Modifier, repository: JapyRepository) {
    var catalogs by remember { mutableStateOf<List<Catalog>>(emptyList()) }
    var loading by remember { mutableStateOf(true) }
    var selectedId by remember { mutableStateOf<Int?>(null) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()

    suspend fun refresh() {
        when (val result = repository.fetchCatalogs()) {
            is ApiResult.Success -> catalogs = result.value
            is ApiResult.Failure -> scope.launch { snackbar.showSnackbar(result.message) }
        }
        loading = false
    }

    LaunchedEffect(Unit) { refresh() }

    val selected = catalogs.find { it.id == selectedId }
    // System Back returns from a catalog's detail view to the catalog list.
    BackHandler(enabled = selected != null) { selectedId = null }
    if (selected != null) {
        CatalogDetailScreen(
            modifier = modifier,
            catalog = selected,
            repository = repository,
            onBack = { selectedId = null },
            onChanged = { scope.launch { refresh() } },
        )
        return
    }

    var showCreateDialog by remember { mutableStateOf(false) }
    var renameTarget by remember { mutableStateOf<Catalog?>(null) }

    Scaffold(
        modifier = modifier,
        topBar = { TopAppBar(title = { Text("Catalogs") }) },
        floatingActionButton = {
            ExtendedFloatingActionButton(onClick = { showCreateDialog = true }, text = { Text("New catalog") }, icon = { Icon(Icons.Default.Add, contentDescription = null) })
        },
        snackbarHost = { SnackbarHost(snackbar) },
    ) { padding ->
        when {
            loading -> Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) { CircularProgressIndicator() }
            catalogs.isEmpty() -> Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) {
                Text("No custom catalogs yet. Create one to get started.", color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            else -> LazyColumn(Modifier.fillMaxSize().padding(padding), contentPadding = PaddingValues(16.dp)) {
                items(catalogs, key = { it.id }) { catalog ->
                    CatalogRow(
                        catalog = catalog,
                        onClick = { selectedId = catalog.id },
                        onRename = { renameTarget = catalog },
                        onDelete = {
                            scope.launch {
                                val result = repository.deleteCatalog(catalog.id)
                                refresh()
                                if (result is ApiResult.Failure) scope.launch { snackbar.showSnackbar(result.message) }
                            }
                        },
                    )
                    Spacer(Modifier.height(8.dp))
                }
            }
        }
    }

    if (showCreateDialog) {
        NameDialog(
            title = "New catalog",
            initialValue = "",
            onDismiss = { showCreateDialog = false },
            onConfirm = { name ->
                when (val result = repository.createCatalog(name)) {
                    is ApiResult.Success -> { showCreateDialog = false; scope.launch { refresh() }; null }
                    is ApiResult.Failure -> result.message
                }
            },
        )
    }

    renameTarget?.let { catalog ->
        NameDialog(
            title = "Rename catalog",
            initialValue = catalog.name,
            onDismiss = { renameTarget = null },
            onConfirm = { name ->
                when (val result = repository.renameCatalog(catalog.id, name)) {
                    is ApiResult.Success -> { renameTarget = null; scope.launch { refresh() }; null }
                    is ApiResult.Failure -> result.message
                }
            },
        )
    }
}

@Composable
private fun CatalogRow(catalog: Catalog, onClick: () -> Unit, onRename: () -> Unit, onDelete: () -> Unit) {
    var menuExpanded by remember { mutableStateOf(false) }
    var confirmDelete by remember { mutableStateOf(false) }

    Card(onClick = onClick, modifier = Modifier.fillMaxWidth()) {
        ListItem(
            headlineContent = { Text(catalog.name, fontWeight = FontWeight.SemiBold) },
            supportingContent = { Text("${catalog.items.size} object(s)") },
            trailingContent = {
                Box {
                    IconButton(onClick = { menuExpanded = true }) {
                        Icon(Icons.Default.MoreVert, contentDescription = "More")
                    }
                    DropdownMenu(expanded = menuExpanded, onDismissRequest = { menuExpanded = false }) {
                        DropdownMenuItem(text = { Text("Rename") }, onClick = { menuExpanded = false; onRename() })
                        DropdownMenuItem(text = { Text("Delete") }, onClick = { menuExpanded = false; confirmDelete = true })
                    }
                }
            },
        )
    }
    if (confirmDelete) {
        AlertDialog(
            onDismissRequest = { confirmDelete = false },
            title = { Text("Delete catalog?") },
            text = { Text("\"${catalog.name}\" and all its objects will be deleted.") },
            confirmButton = { TextButton(onClick = { confirmDelete = false; onDelete() }) { Text("Delete") } },
            dismissButton = { TextButton(onClick = { confirmDelete = false }) { Text("Cancel") } },
        )
    }
}

@Composable
private fun NameDialog(
    title: String,
    initialValue: String,
    onDismiss: () -> Unit,
    /** Returns the error to show inside the dialog, or null once the change was applied. */
    onConfirm: suspend (String) -> String?,
) {
    var value by remember { mutableStateOf(initialValue) }
    var saving by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(title) },
        text = {
            // The dialog window covers the screen's snackbar host, so the error is shown here.
            OutlinedTextField(
                value = value, onValueChange = { if (it.length <= 80) { value = it; error = null } },
                singleLine = true, label = { Text("Name") },
                isError = error != null,
                supportingText = error?.let { { Text(it) } },
            )
        },
        confirmButton = {
            TextButton(
                onClick = {
                    if (value.isNotBlank() && !saving) {
                        saving = true
                        scope.launch {
                            error = onConfirm(value.trim())
                            saving = false
                        }
                    }
                },
                enabled = value.isNotBlank() && !saving,
            ) {
                Text("Save")
            }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
    )
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun CatalogDetailScreen(
    modifier: Modifier,
    catalog: Catalog,
    repository: JapyRepository,
    onBack: () -> Unit,
    onChanged: () -> Unit,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val snackbar = remember { SnackbarHostState() }
    var showAddDialog by remember { mutableStateOf(false) }
    var editTarget by remember { mutableStateOf<CatalogItem?>(null) }
    var importing by remember { mutableStateOf(false) }
    // Off by default: re-importing the same catalog always inserted a second
    // copy of every object (catalog_items has no uniqueness constraint on
    // name) -- this merges by name instead, updating existing objects.
    var mergeOnImport by remember { mutableStateOf(false) }

    val csvPicker = rememberLauncherForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        if (uri == null) return@rememberLauncherForActivityResult
        importing = true
        scope.launch {
            // Read off the main thread, and never more than the server accepts (1 MB).
            val bytes = withContext(Dispatchers.IO) {
                try {
                    context.contentResolver.openInputStream(uri)?.use { input ->
                        val buffer = java.io.ByteArrayOutputStream()
                        val chunk = ByteArray(8192)
                        while (buffer.size() <= MAX_CSV_BYTES) {
                            val n = input.read(chunk)
                            if (n < 0) break
                            buffer.write(chunk, 0, n)
                        }
                        buffer.toByteArray()
                    }
                } catch (e: Exception) {
                    null
                }
            }
            val message = if (bytes == null) {
                "Could not read the selected file"
            } else if (bytes.size > MAX_CSV_BYTES) {
                "The file is too large (max 1 MB)"
            } else {
                when (val result = repository.importCsv(catalog.id, "import.csv", bytes, merge = mergeOnImport)) {
                    is ApiResult.Success -> {
                        onChanged()
                        val imported = result.value
                        if (imported.warning != null) imported.warning
                        else if (mergeOnImport) "Imported/updated ${imported.count} object(s)"
                        else "Imported ${imported.count} object(s)"
                    }
                    is ApiResult.Failure -> result.message
                }
            }
            importing = false
            // showSnackbar() suspends until the snackbar times out; don't hold the UI state behind it.
            scope.launch { snackbar.showSnackbar(message) }
        }
    }

    Scaffold(
        modifier = modifier,
        topBar = {
            TopAppBar(
                title = { Text(catalog.name) },
                navigationIcon = {
                    IconButton(onClick = onBack) { Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back") }
                },
            )
        },
        floatingActionButton = {
            ExtendedFloatingActionButton(onClick = { showAddDialog = true }, text = { Text("Add object") }, icon = { Icon(Icons.Default.Add, contentDescription = null) })
        },
        snackbarHost = { SnackbarHost(snackbar) },
    ) { padding ->
        Column(Modifier.fillMaxSize().padding(padding)) {
            Row(
                modifier = Modifier.fillMaxWidth().padding(16.dp, 8.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                TextButton(onClick = { if (!importing) csvPicker.launch("*/*") }, enabled = !importing) {
                    Icon(Icons.Default.UploadFile, contentDescription = null)
                    Spacer(Modifier.width(4.dp))
                    Text(if (importing) "Importing…" else "Import CSV")
                }
                TextButton(onClick = {
                    enqueueAuthenticatedDownload(context, repository, "/catalog/import-template", "japyscope-catalog-import-template.csv")
                }) { Text("Sample CSV") }
                TextButton(onClick = {
                    val fileName = catalog.name.replace(Regex("[^A-Za-z0-9 _.-]+"), "_").trim(' ', '.', '_').ifEmpty { "catalog" }
                    enqueueAuthenticatedDownload(context, repository, "/catalog/${catalog.id}/export", "$fileName.csv")
                }) { Text("Export CSV") }
            }
            Row(
                modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Checkbox(checked = mergeOnImport, onCheckedChange = { mergeOnImport = it })
                Text("Update existing objects by name instead of duplicating them", style = MaterialTheme.typography.bodySmall)
            }

            if (catalog.items.isEmpty()) {
                Box(Modifier.fillMaxSize(), Alignment.Center) {
                    Text("No objects in this catalog.", color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
            } else {
                LazyColumn(contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp)) {
                    items(catalog.items, key = { it.id }) { item ->
                        ItemRow(
                            item = item,
                            onEdit = { editTarget = item },
                            onDelete = {
                                scope.launch {
                                    val result = repository.deleteItem(item.id)
                                    onChanged()
                                    if (result is ApiResult.Failure) scope.launch { snackbar.showSnackbar(result.message) }
                                }
                            },
                        )
                        Spacer(Modifier.height(8.dp))
                    }
                }
            }
        }
    }

    if (showAddDialog) {
        ItemDialog(
            title = "Add object",
            initial = null,
            repository = repository,
            snackbar = snackbar,
            onDismiss = { showAddDialog = false },
            onConfirm = { name, ra, dec, type, note ->
                when (val result = repository.addItem(catalog.id, name, ra, dec, type, note)) {
                    is ApiResult.Success -> { showAddDialog = false; onChanged(); null }
                    is ApiResult.Failure -> result.message
                }
            },
        )
    }

    editTarget?.let { item ->
        ItemDialog(
            title = "Edit object",
            initial = item,
            repository = repository,
            snackbar = snackbar,
            onDismiss = { editTarget = null },
            onConfirm = { name, ra, dec, type, note ->
                when (val result = repository.editItem(item.id, name, ra, dec, type, note)) {
                    is ApiResult.Success -> { editTarget = null; onChanged(); null }
                    is ApiResult.Failure -> result.message
                }
            },
        )
    }
}

@Composable
private fun ItemRow(item: CatalogItem, onEdit: () -> Unit, onDelete: () -> Unit) {
    var confirmDelete by remember { mutableStateOf(false) }
    Card(modifier = Modifier.fillMaxWidth()) {
        ListItem(
            headlineContent = { Text(item.name, fontWeight = FontWeight.SemiBold) },
            supportingContent = {
                val details = listOfNotNull(
                    item.type.takeIf(String::isNotBlank),
                    item.ra.takeIf(String::isNotBlank)?.let { "RA $it" },
                    item.dec.takeIf(String::isNotBlank)?.let { "Dec $it" },
                ).joinToString(" · ")
                if (details.isNotBlank()) Text(details)
            },
            trailingContent = {
                Row {
                    IconButton(onClick = onEdit) { Icon(Icons.Default.Edit, contentDescription = "Edit") }
                    IconButton(onClick = { confirmDelete = true }) { Icon(Icons.Default.Delete, contentDescription = "Delete") }
                }
            },
        )
    }
    if (confirmDelete) {
        AlertDialog(
            onDismissRequest = { confirmDelete = false },
            title = { Text("Delete ${item.name}?") },
            confirmButton = { TextButton(onClick = { confirmDelete = false; onDelete() }) { Text("Delete") } },
            dismissButton = { TextButton(onClick = { confirmDelete = false }) { Text("Cancel") } },
        )
    }
}

@Composable
private fun ItemDialog(
    title: String,
    initial: CatalogItem?,
    repository: JapyRepository,
    snackbar: SnackbarHostState,
    onDismiss: () -> Unit,
    /** Returns the error to show inside the dialog, or null once the change was applied. */
    onConfirm: suspend (name: String, ra: String, dec: String, type: String, note: String) -> String?,
) {
    var name by remember { mutableStateOf(initial?.name ?: "") }
    var ra by remember { mutableStateOf(initial?.ra ?: "") }
    var dec by remember { mutableStateOf(initial?.dec ?: "") }
    var type by remember { mutableStateOf(initial?.type ?: "") }
    var note by remember { mutableStateOf(initial?.note ?: "") }
    var lookingUp by remember { mutableStateOf(false) }
    var saving by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(title) },
        text = {
            Column {
                OutlinedTextField(name, { name = it }, label = { Text("Name (e.g. M31)") }, singleLine = true)
                Spacer(Modifier.height(8.dp))
                TextButton(
                    enabled = !lookingUp && name.isNotBlank(),
                    onClick = {
                        val query = name.trim()
                        lookingUp = true
                        scope.launch {
                            when (val result = repository.lookupObject(query)) {
                                is ApiResult.Success -> {
                                    ra = result.value.ra
                                    dec = result.value.dec
                                    if (type.isBlank()) type = result.value.type
                                }
                                is ApiResult.Failure -> snackbar.showSnackbar(result.message)
                            }
                            lookingUp = false
                        }
                    },
                ) { Text(if (lookingUp) "Looking up…" else "Look up online") }
                Spacer(Modifier.height(8.dp))
                OutlinedTextField(ra, { ra = it }, label = { Text("RA (HH:MM:SS or deg)") }, singleLine = true)
                Spacer(Modifier.height(8.dp))
                OutlinedTextField(dec, { dec = it }, label = { Text("Dec (±DD:MM:SS or deg)") }, singleLine = true)
                Spacer(Modifier.height(8.dp))
                OutlinedTextField(type, { type = it }, label = { Text("Type (Galaxy, Nebula...)") }, singleLine = true)
                Spacer(Modifier.height(8.dp))
                OutlinedTextField(note, { note = it }, label = { Text("Note") }, singleLine = true)
                // The dialog window covers the screen's snackbar host (and the keyboard the
                // bottom of the screen), so the server's validation message is shown here.
                if (error != null) {
                    Spacer(Modifier.height(8.dp))
                    Text(error!!, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
                }
            }
        },
        confirmButton = {
            TextButton(
                onClick = {
                    if (name.isNotBlank() && !saving) {
                        saving = true
                        error = null
                        scope.launch {
                            error = onConfirm(name.trim(), ra.trim(), dec.trim(), type.trim(), note.trim())
                            saving = false
                        }
                    }
                },
                enabled = name.isNotBlank() && !saving,
            ) { Text(if (saving) "Saving…" else "Save") }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
    )
}
