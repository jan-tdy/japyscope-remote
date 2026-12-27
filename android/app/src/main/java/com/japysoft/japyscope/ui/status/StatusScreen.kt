package com.japysoft.japyscope.ui.status

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.japysoft.japyscope.ui.rememberIsStarted
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.data.api.MountStatus
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

private val STATE_FIELDS = listOf("ra", "dec", "alt", "az", "tracking", "aligned", "parked")

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun StatusScreen(modifier: Modifier = Modifier, repository: JapyRepository) {
    var status by remember { mutableStateOf<MountStatus?>(null) }
    var error by remember { mutableStateOf<String?>(null) }
    var toggling by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    suspend fun refresh() {
        when (val result = repository.fetchStatus()) {
            is ApiResult.Success -> { status = result.value; error = null }
            is ApiResult.Failure -> error = result.message
        }
    }

    LaunchedEffect(Unit) { refresh() }

    // While live, the device's status.html polled every 2s with a meta-refresh; this mirrors
    // that cadence for the native screen.
    val started = rememberIsStarted()
    DisposableEffect(status?.live, started) {
        val job = scope.launch {
            while (started && status?.live == true) {
                delay(2000)
                refresh()
            }
        }
        onDispose { job.cancel() }
    }

    Scaffold(
        modifier = modifier,
        topBar = {
            TopAppBar(
                title = { Text("Status") },
                actions = {
                    IconButton(onClick = { scope.launch { refresh() } }) {
                        Icon(Icons.Default.Refresh, contentDescription = "Refresh")
                    }
                },
            )
        },
    ) { padding ->
        val current = status
        if (current == null && error == null) {
            Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) { CircularProgressIndicator() }
            return@Scaffold
        }

        LazyColumn(modifier = Modifier.fillMaxSize().padding(padding), contentPadding = PaddingValues(16.dp)) {
            if (error != null) {
                item { ErrorCard(error!!) }
            }
            if (current != null) {
                item { SectionTitle("Mount Status") }
                item {
                    InfoCard {
                        for (field in STATE_FIELDS) {
                            InfoRow(field.replaceFirstChar(Char::uppercase), current.state[field] ?: "unknown")
                        }
                    }
                }

                item { SectionTitle("INDI") }
                item {
                    InfoCard {
                        InfoRow("indiserver process", if (current.indiserverRunning) "running" else "not running")
                        InfoRow("Mount driver process", if (current.driverRunning) "running" else "not running")
                        InfoRow("Mount connection", mountConnectionLabel(current.indiConnected))
                    }
                }

                item {
                    Spacer(Modifier.height(4.dp))
                    Button(
                        onClick = {
                            toggling = true
                            scope.launch {
                                when (val result = repository.setLiveView(start = current.live.not())) {
                                    is ApiResult.Success -> { status = result.value; error = null }
                                    is ApiResult.Failure -> error = result.message
                                }
                                toggling = false
                            }
                        },
                        enabled = !toggling,
                        colors = if (current.live) {
                            ButtonDefaults.buttonColors(containerColor = MaterialTheme.colorScheme.error)
                        } else {
                            ButtonDefaults.buttonColors()
                        },
                    ) { Text(if (current.live) "Stop live view" else "Start live view") }
                }
                item {
                    Text(
                        text = if (current.live) "Live view is active; refreshing every two seconds."
                        else "Showing last-known static values. Live position does not start until requested.",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }

                item { SectionTitle("System Status") }
                item {
                    InfoCard {
                        InfoRow("Uptime", current.telemetry["uptime"] ?: "N/A")
                        InfoRow("CPU Temperature", current.telemetry["cpu_temp"] ?: "N/A")
                        InfoRow("CPU Load Average", current.telemetry["cpu_load"] ?: "N/A")
                        InfoRow("Memory (RAM)", current.telemetry["ram_usage"] ?: "N/A")
                        InfoRow("Disk Storage", current.telemetry["disk_usage"] ?: "N/A")
                    }
                }
            }
        }
    }
}

private fun mountConnectionLabel(indiConnected: String?): String = when {
    indiConnected == null -> "unknown"
    indiConnected.lowercase() in listOf("1", "true", "yes", "on") -> "connected"
    else -> "disconnected"
}

@Composable
private fun SectionTitle(text: String) {
    Text(
        text = text,
        style = MaterialTheme.typography.titleMedium,
        fontWeight = FontWeight.SemiBold,
        modifier = Modifier.padding(top = 12.dp, bottom = 8.dp),
    )
}

@Composable
private fun InfoCard(content: @Composable ColumnScope.() -> Unit) {
    Card(modifier = Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp), content = content)
    }
}

@Composable
private fun InfoRow(label: String, value: String) {
    Row(
        modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
        horizontalArrangement = Arrangement.SpaceBetween,
    ) {
        Text(label, fontWeight = FontWeight.Medium, modifier = Modifier.weight(1f))
        Text(value, color = MaterialTheme.colorScheme.onSurfaceVariant)
    }
}

@Composable
private fun ErrorCard(message: String) {
    Card(
        modifier = Modifier.fillMaxWidth().padding(bottom = 12.dp),
        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.errorContainer),
    ) {
        Text(message, modifier = Modifier.padding(12.dp), color = MaterialTheme.colorScheme.onErrorContainer)
    }
}
