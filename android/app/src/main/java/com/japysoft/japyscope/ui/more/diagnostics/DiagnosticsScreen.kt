package com.japysoft.japyscope.ui.more.diagnostics

import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.widget.Toast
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
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.ExposedDropdownMenuBox
import androidx.compose.material3.ExposedDropdownMenuDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.MenuAnchorType
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.Diagnostics
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.data.api.LogEntry
import com.japysoft.japyscope.data.enqueueAuthenticatedDownload
import kotlinx.coroutines.launch

private val UNITS = listOf(
    "all" to "All JapyScope Services",
    "app" to "japyscope-app (Controller)",
    "webui" to "japyscope-webui (Web UI)",
    "wifi" to "japyscope-wifi-ap (Wi-Fi AP)",
    "splash" to "japyscope-splash (E-Ink Splash)",
    "update" to "japyscope-update (Updater)",
)
private val LINE_COUNTS = listOf(50, 100, 200, 500)
// Order and default (all on) match diagnostics.html's own three .log-level-filter checkboxes.
private val LOG_LEVELS = listOf("error" to "Error", "warning" to "Warning", "info" to "Info")

/** Mirrors diagnostics.html's filterLogs(): level membership, then a
 * case-insensitive substring match across unit + message + the full raw line. */
private fun LogEntry.matchesFilter(selectedLevels: Set<String>, query: String): Boolean {
    if (level !in selectedLevels) return false
    val needle = query.trim()
    if (needle.isEmpty()) return true
    return "$unit $message $raw".contains(needle, ignoreCase = true)
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun DiagnosticsScreen(modifier: Modifier = Modifier, repository: JapyRepository, onBack: () -> Unit) {
    val context = LocalContext.current
    var unit by remember { mutableStateOf("all") }
    var lines by remember { mutableIntStateOf(100) }
    var diagnostics by remember { mutableStateOf<Diagnostics?>(null) }
    var loading by remember { mutableStateOf(true) }
    var selectedLevels by remember { mutableStateOf(LOG_LEVELS.map { it.first }.toSet()) }
    var textFilter by remember { mutableStateOf("") }
    val scope = rememberCoroutineScope()

    suspend fun refresh() {
        loading = true
        when (val result = repository.fetchDiagnostics(unit, lines)) {
            is ApiResult.Success -> diagnostics = result.value
            is ApiResult.Failure -> Toast.makeText(context, result.message, Toast.LENGTH_LONG).show()
        }
        loading = false
    }

    LaunchedEffect(unit, lines) { refresh() }

    fun openUrl(url: String) {
        try {
            context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
        } catch (e: ActivityNotFoundException) {
            Toast.makeText(context, "No app available to open this link", Toast.LENGTH_SHORT).show()
        }
    }

    Scaffold(
        modifier = modifier,
        topBar = {
            TopAppBar(
                title = { Text("Diagnostics") },
                navigationIcon = { IconButton(onClick = onBack) { Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back") } },
            )
        },
    ) { padding ->
        Column(Modifier.fillMaxSize().padding(padding)) {
            Row(Modifier.fillMaxWidth().padding(16.dp, 8.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Dropdown(
                    modifier = Modifier.weight(1.4f),
                    label = "Service",
                    options = UNITS.map { it.second },
                    selectedIndex = UNITS.indexOfFirst { it.first == unit }.coerceAtLeast(0),
                    onSelected = { unit = UNITS[it].first },
                )
                Dropdown(
                    modifier = Modifier.weight(0.8f),
                    label = "Lines",
                    options = LINE_COUNTS.map { it.toString() },
                    selectedIndex = LINE_COUNTS.indexOf(lines).coerceAtLeast(0),
                    onSelected = { lines = LINE_COUNTS[it] },
                )
            }

            Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp), horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                TextButton(onClick = { scope.launch { refresh() } }, enabled = !loading) { Text("Refresh") }
                TextButton(onClick = {
                    enqueueAuthenticatedDownload(context, repository, "/diagnostics/logs.txt", "japyscope-logs.txt")
                }) { Text("Download logs") }
                diagnostics?.let { d ->
                    TextButton(onClick = { openUrl(d.mailtoUrl) }) { Text("Send logs") }
                    TextButton(onClick = { openUrl(d.issueUrl) }) { Text("Report issue") }
                }
            }
            Spacer(Modifier.height(4.dp))

            val allEntries = diagnostics?.entries.orEmpty()
            Row(
                Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
                horizontalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                for ((value, label) in LOG_LEVELS) {
                    FilterChip(
                        selected = value in selectedLevels,
                        onClick = { selectedLevels = if (value in selectedLevels) selectedLevels - value else selectedLevels + value },
                        label = { Text(label) },
                    )
                }
            }
            OutlinedTextField(
                value = textFilter,
                onValueChange = { textFilter = it },
                label = { Text("Search message or service") },
                singleLine = true,
                modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
            )

            val filteredEntries = allEntries.filter { it.matchesFilter(selectedLevels, textFilter) }
            when {
                loading && diagnostics == null -> Box(Modifier.fillMaxSize(), Alignment.Center) { CircularProgressIndicator() }
                allEntries.isEmpty() -> Box(Modifier.fillMaxSize(), Alignment.Center) {
                    Text("No structured log entries.", color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
                filteredEntries.isEmpty() -> Box(Modifier.fillMaxSize(), Alignment.Center) {
                    Text("No entries match.", color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
                else -> LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(16.dp)) {
                    items(filteredEntries) { entry -> LogEntryCard(entry) }
                }
            }
        }
    }
}

@Composable
private fun LogEntryCard(entry: LogEntry) {
    var expanded by remember { mutableStateOf(false) }
    val levelColor = when (entry.level) {
        "error" -> MaterialTheme.colorScheme.error
        "warning" -> LogWarningColor
        else -> MaterialTheme.colorScheme.onSurfaceVariant
    }
    Card(
        modifier = Modifier.fillMaxWidth().padding(bottom = 8.dp),
        onClick = { expanded = !expanded },
    ) {
        Column(Modifier.padding(12.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(entry.level.uppercase(), color = levelColor, fontWeight = FontWeight.Bold, style = MaterialTheme.typography.labelMedium)
                if (entry.timestamp.isNotBlank()) Text(entry.timestamp, style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                Text(entry.unit, style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            Spacer(Modifier.height(2.dp))
            Text(entry.message, maxLines = if (expanded) Int.MAX_VALUE else 2)
            if (expanded && entry.raw != entry.message) {
                Spacer(Modifier.height(6.dp))
                Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant)) {
                    Text(
                        entry.raw,
                        style = MaterialTheme.typography.bodySmall,
                        fontFamily = FontFamily.Monospace,
                        modifier = Modifier.padding(8.dp),
                    )
                }
            }
        }
    }
}

private val LogWarningColor = Color(0xFFB8860B)

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun Dropdown(modifier: Modifier = Modifier, label: String, options: List<String>, selectedIndex: Int, onSelected: (Int) -> Unit) {
    var expanded by remember { mutableStateOf(false) }
    ExposedDropdownMenuBox(expanded = expanded, onExpandedChange = { expanded = it }, modifier = modifier) {
        OutlinedTextField(
            value = options.getOrElse(selectedIndex) { "" },
            onValueChange = {},
            readOnly = true,
            label = { Text(label) },
            trailingIcon = { ExposedDropdownMenuDefaults.TrailingIcon(expanded = expanded) },
            modifier = Modifier.menuAnchor(MenuAnchorType.PrimaryNotEditable).fillMaxWidth(),
        )
        ExposedDropdownMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
            options.forEachIndexed { index, option ->
                DropdownMenuItem(
                    text = { Text(option) },
                    onClick = { onSelected(index); expanded = false },
                )
            }
        }
    }
}
