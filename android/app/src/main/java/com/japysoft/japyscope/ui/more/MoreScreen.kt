package com.japysoft.japyscope.ui.more

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.Logout
import androidx.compose.material.icons.filled.ChevronRight
import androidx.compose.material.icons.filled.Info
import androidx.compose.material.icons.filled.PowerSettingsNew
import androidx.compose.material.icons.filled.SettingsInputAntenna
import androidx.compose.material.icons.filled.SwapHoriz
import androidx.compose.material.icons.filled.Terminal
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.ListItem
import androidx.compose.material3.Scaffold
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
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.unit.dp
import com.japysoft.japyscope.BuildConfig
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.discovery.JapyDevice
import com.japysoft.japyscope.ui.more.connectors.ConnectorsScreen
import com.japysoft.japyscope.ui.more.diagnostics.DiagnosticsScreen
import kotlinx.coroutines.launch

private sealed interface MoreDestination {
    data object Menu : MoreDestination
    data object Connectors : MoreDestination
    data object Diagnostics : MoreDestination
    data object Power : MoreDestination
    data object About : MoreDestination
}

@Composable
fun MoreScreen(
    modifier: Modifier = Modifier,
    device: JapyDevice,
    repository: JapyRepository,
    onSwitchDevice: () -> Unit,
    onLoggedOut: () -> Unit,
) {
    var destination by remember { mutableStateOf<MoreDestination>(MoreDestination.Menu) }
    // System Back leaves a sub-screen instead of the whole app.
    BackHandler(enabled = destination != MoreDestination.Menu) { destination = MoreDestination.Menu }

    when (destination) {
        MoreDestination.Connectors -> ConnectorsScreen(
            modifier = modifier, repository = repository, onBack = { destination = MoreDestination.Menu },
        )
        MoreDestination.Diagnostics -> DiagnosticsScreen(
            modifier = modifier, repository = repository, onBack = { destination = MoreDestination.Menu },
        )
        MoreDestination.Power -> PowerScreen(
            modifier = modifier, repository = repository, onBack = { destination = MoreDestination.Menu },
        )
        MoreDestination.About -> AboutScreen(
            modifier = modifier, device = device, repository = repository, onBack = { destination = MoreDestination.Menu },
        )
        MoreDestination.Menu -> MoreMenu(
            modifier = modifier,
            repository = repository,
            onOpenConnectors = { destination = MoreDestination.Connectors },
            onOpenDiagnostics = { destination = MoreDestination.Diagnostics },
            onOpenPower = { destination = MoreDestination.Power },
            onOpenAbout = { destination = MoreDestination.About },
            onSwitchDevice = onSwitchDevice,
            onLoggedOut = onLoggedOut,
        )
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun MoreMenu(
    modifier: Modifier,
    repository: JapyRepository,
    onOpenConnectors: () -> Unit,
    onOpenDiagnostics: () -> Unit,
    onOpenPower: () -> Unit,
    onOpenAbout: () -> Unit,
    onSwitchDevice: () -> Unit,
    onLoggedOut: () -> Unit,
) {
    var confirmLogout by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    Scaffold(modifier = modifier, topBar = { TopAppBar(title = { Text("More") }) }) { padding ->
        Column(Modifier.padding(padding)) {
            MenuRow(icon = Icons.Default.SettingsInputAntenna, title = "Connectors", subtitle = "Visual Astro and other integrations", onClick = onOpenConnectors)
            MenuRow(icon = Icons.Default.Terminal, title = "Diagnostics", subtitle = "Service logs and log bundle", onClick = onOpenDiagnostics)
            MenuRow(icon = Icons.Default.PowerSettingsNew, title = "Power & services", subtitle = "Restart services, reboot, power off", onClick = onOpenPower)
            MenuRow(icon = Icons.Default.Info, title = "About", subtitle = "App and device info", onClick = onOpenAbout)
            MenuRow(icon = Icons.Default.SwapHoriz, title = "Switch device", subtitle = null, onClick = onSwitchDevice)
            MenuRow(icon = Icons.AutoMirrored.Filled.Logout, title = "Log out", subtitle = null, onClick = { confirmLogout = true })
        }
    }

    if (confirmLogout) {
        AlertDialog(
            onDismissRequest = { confirmLogout = false },
            title = { Text("Log out?") },
            confirmButton = {
                TextButton(onClick = {
                    confirmLogout = false
                    scope.launch { repository.logout(); onLoggedOut() }
                }) { Text("Log out") }
            },
            dismissButton = { TextButton(onClick = { confirmLogout = false }) { Text("Cancel") } },
        )
    }
}

@Composable
private fun MenuRow(icon: ImageVector, title: String, subtitle: String?, onClick: () -> Unit) {
    ListItem(
        modifier = Modifier.fillMaxWidth().clickable(onClick = onClick),
        leadingContent = { Icon(icon, contentDescription = null) },
        headlineContent = { Text(title) },
        supportingContent = subtitle?.let { { Text(it) } },
        trailingContent = { Icon(Icons.Default.ChevronRight, contentDescription = null) },
    )
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun AboutScreen(modifier: Modifier, device: JapyDevice, repository: JapyRepository, onBack: () -> Unit) {
    var firmwareVersion by remember { mutableStateOf("…") }
    LaunchedEffect(Unit) {
        firmwareVersion = when (val result = repository.fetchSystem()) {
            is ApiResult.Success -> result.value.version
            is ApiResult.Failure -> "unavailable"
        }
    }
    Scaffold(
        modifier = modifier,
        topBar = {
            TopAppBar(
                title = { Text("About") },
                navigationIcon = { IconButton(onClick = onBack) { Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back") } },
            )
        },
    ) { padding ->
        Column(Modifier.padding(padding).padding(16.dp)) {
            ListItem(headlineContent = { Text("App version") }, supportingContent = { Text(BuildConfig.VERSION_NAME) })
            ListItem(headlineContent = { Text("JapyScope version") }, supportingContent = { Text(firmwareVersion) })
            ListItem(headlineContent = { Text("Device") }, supportingContent = { Text(device.name) })
            ListItem(headlineContent = { Text("Address") }, supportingContent = { Text("${device.host}:${device.port}") })
        }
    }
}
