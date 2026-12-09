package com.japysoft.japyscope.ui.controls

import android.Manifest
import android.content.pm.PackageManager
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.clickable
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
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Build
import androidx.compose.material.icons.filled.ChevronRight
import androidx.compose.material.icons.filled.CloudDownload
import androidx.compose.material.icons.filled.Code
import androidx.compose.material.icons.filled.Language
import androidx.compose.material.icons.filled.LocationOn
import androidx.compose.material.icons.filled.Palette
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.ListItem
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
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
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.AppSettings
import com.japysoft.japyscope.data.api.ControlsState
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.data.api.SystemState
import com.japysoft.japyscope.data.requestCurrentLocation
import kotlinx.coroutines.launch

/** Controls tab: a menu mirroring the hand controller's own on-device Menu
 * (Location, Display language, Interface theme, maintenance scripts) plus
 * System (Wi-Fi, service restarts, updates, power) -- moved here from the
 * Settings tab, since these are one-off actions, not settings saved
 * together. Deliberately excludes Sudo Password (no reason to make it
 * reachable from a phone that stays logged in), and anything that's only
 * ever controller-process-local runtime state with no Web UI/API handle at
 * all: Alignment and Park (mount motion, out of scope here same as
 * before), Backlight, mount interface/Bluetooth pairing ("Connection"),
 * Wi-Fi access code, and Time Sync (status-only, nothing to control). */
@Composable
fun ControlsScreen(modifier: Modifier = Modifier, repository: JapyRepository) {
    var destination by remember { mutableStateOf<ControlsDestination>(ControlsDestination.Menu) }

    when (destination) {
        ControlsDestination.Menu -> ControlsMenu(modifier = modifier, onNavigate = { destination = it })
        ControlsDestination.Location -> LocationScreen(modifier = modifier, repository = repository, onBack = { destination = ControlsDestination.Menu })
        ControlsDestination.Language -> LanguageScreen(modifier = modifier, repository = repository, onBack = { destination = ControlsDestination.Menu })
        ControlsDestination.Theme -> ThemeScreen(modifier = modifier, repository = repository, onBack = { destination = ControlsDestination.Menu })
        ControlsDestination.CustomScripts -> ScriptsScreen(
            modifier = modifier, repository = repository, official = false, onBack = { destination = ControlsDestination.Menu },
        )
        ControlsDestination.OfficialScripts -> ScriptsScreen(
            modifier = modifier, repository = repository, official = true, onBack = { destination = ControlsDestination.Menu },
        )
        ControlsDestination.System -> SystemScreen(modifier = modifier, repository = repository, onBack = { destination = ControlsDestination.Menu })
    }
}

private sealed interface ControlsDestination {
    data object Menu : ControlsDestination
    data object Location : ControlsDestination
    data object Language : ControlsDestination
    data object Theme : ControlsDestination
    data object CustomScripts : ControlsDestination
    data object OfficialScripts : ControlsDestination
    data object System : ControlsDestination
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun ControlsMenu(modifier: Modifier, onNavigate: (ControlsDestination) -> Unit) {
    Scaffold(modifier = modifier, topBar = { TopAppBar(title = { Text("Controls") }) }) { padding ->
        Column(Modifier.padding(padding).verticalScroll(rememberScrollState())) {
            MenuRow(Icons.Default.LocationOn, "Location", "Latitude, longitude, elevation, timezone") { onNavigate(ControlsDestination.Location) }
            MenuRow(Icons.Default.Language, "Display language", "The hand controller's own e-ink screen") { onNavigate(ControlsDestination.Language) }
            MenuRow(Icons.Default.Palette, "Interface theme", null) { onNavigate(ControlsDestination.Theme) }
            MenuRow(Icons.Default.Code, "Custom scripts", "Found in the device's custom scripts folder") { onNavigate(ControlsDestination.CustomScripts) }
            MenuRow(Icons.Default.CloudDownload, "Official scripts", "From the japyscope/scripts repository") { onNavigate(ControlsDestination.OfficialScripts) }
            MenuRow(Icons.Default.Build, "System", "Wi-Fi, service restarts, updates, power") { onNavigate(ControlsDestination.System) }
        }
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
private fun SubScaffold(
    title: String,
    onBack: () -> Unit,
    modifier: Modifier = Modifier,
    snackbar: SnackbarHostState,
    content: @Composable (PaddingValues) -> Unit,
) {
    Scaffold(
        modifier = modifier,
        topBar = {
            TopAppBar(
                title = { Text(title) },
                navigationIcon = { IconButton(onClick = onBack) { Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back") } },
            )
        },
        snackbarHost = { SnackbarHost(snackbar) },
        content = content,
    )
}

@Composable
private fun LocationScreen(modifier: Modifier, repository: JapyRepository, onBack: () -> Unit) {
    var settings by remember { mutableStateOf<AppSettings?>(null) }
    var saving by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()

    LaunchedEffect(Unit) {
        when (val result = repository.fetchSettings()) {
            is ApiResult.Success -> settings = result.value
            is ApiResult.Failure -> snackbar.showSnackbar(result.message)
        }
    }

    SubScaffold(title = "Location", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        val current = settings
        if (current == null) {
            Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) { CircularProgressIndicator() }
            return@SubScaffold
        }
        var draft by remember(current) { mutableStateOf(current) }

        Column(Modifier.fillMaxSize().padding(padding).padding(16.dp).verticalScroll(rememberScrollState())) {
            LocationFields(draft = draft, onDraftChange = { draft = it })
            Spacer(Modifier.height(16.dp))
            Button(
                onClick = {
                    saving = true
                    scope.launch {
                        // Sends every settings field, not just location -- same as the
                        // Settings tab's own Save button -- but since `draft` started
                        // from the last-fetched values, anything else goes back
                        // unchanged; only the location fields here were edited.
                        when (val result = repository.saveSettings(draft)) {
                            is ApiResult.Success -> snackbar.showSnackbar("Location saved.")
                            is ApiResult.Failure -> snackbar.showSnackbar(result.message)
                        }
                        saving = false
                    }
                },
                enabled = !saving,
                modifier = Modifier.fillMaxWidth(),
            ) { Text(if (saving) "Saving…" else "Save location") }
        }
    }
}

@Composable
private fun LocationFields(draft: AppSettings, onDraftChange: (AppSettings) -> Unit) {
    val context = LocalContext.current
    var locationError by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()

    fun fetchLocation() {
        scope.launch {
            val location = requestCurrentLocation(context)
            if (location == null) {
                locationError = "Couldn't get location. Make sure Location is turned on."
            } else {
                locationError = null
                onDraftChange(
                    draft.copy(
                        latitude = "%.6f".format(location.latitude),
                        longitude = "%.6f".format(location.longitude),
                        elevationM = if (location.hasAltitude()) location.altitude.toInt().toString() else draft.elevationM,
                    ),
                )
            }
        }
    }

    val permissionLauncher = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) fetchLocation() else locationError = "Location permission denied."
    }

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp)) {
            OutlinedTextField(
                value = draft.latitude, onValueChange = { onDraftChange(draft.copy(latitude = it)) },
                label = { Text("Latitude") }, singleLine = true, modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            OutlinedTextField(
                value = draft.longitude, onValueChange = { onDraftChange(draft.copy(longitude = it)) },
                label = { Text("Longitude") }, singleLine = true, modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            OutlinedTextField(
                value = draft.elevationM, onValueChange = { onDraftChange(draft.copy(elevationM = it)) },
                label = { Text("Elevation (m)") }, singleLine = true, modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            OutlinedTextField(
                value = draft.timezone, onValueChange = { onDraftChange(draft.copy(timezone = it)) },
                label = { Text("Timezone (e.g. Europe/Madrid)") }, singleLine = true, modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            OutlinedButton(onClick = {
                val granted = ContextCompat.checkSelfPermission(
                    context, Manifest.permission.ACCESS_FINE_LOCATION,
                ) == PackageManager.PERMISSION_GRANTED
                if (granted) fetchLocation() else permissionLauncher.launch(Manifest.permission.ACCESS_FINE_LOCATION)
            }) { Text("📍 Use this device's location") }
            if (locationError != null) {
                Spacer(Modifier.height(4.dp))
                Text(locationError!!, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
            }
        }
    }
}

@Composable
private fun rememberControlsState(repository: JapyRepository, snackbar: SnackbarHostState): Pair<ControlsState?, (ControlsState) -> Unit> {
    var controls by remember { mutableStateOf<ControlsState?>(null) }
    LaunchedEffect(Unit) {
        when (val result = repository.fetchControls()) {
            is ApiResult.Success -> controls = result.value
            is ApiResult.Failure -> snackbar.showSnackbar(result.message)
        }
    }
    return controls to { controls = it }
}

@Composable
private fun LanguageScreen(modifier: Modifier, repository: JapyRepository, onBack: () -> Unit) {
    var busy by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()
    val (controls, setControls) = rememberControlsState(repository, snackbar)

    SubScaffold(title = "Display language", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        val current = controls
        if (current == null) {
            Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) { CircularProgressIndicator() }
            return@SubScaffold
        }
        Column(Modifier.fillMaxSize().padding(padding).padding(16.dp)) {
            Text(
                "Applies to the hand controller's own e-ink screen, not this app.",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            Spacer(Modifier.height(8.dp))
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    for (lang in current.languages) {
                        FilterChip(
                            selected = current.language == lang.code,
                            onClick = {
                                busy = true
                                scope.launch {
                                    when (val result = repository.runControlsAction("set-language", mapOf("language" to lang.code))) {
                                        is ApiResult.Success -> setControls(result.value)
                                        is ApiResult.Failure -> snackbar.showSnackbar(result.message)
                                    }
                                    busy = false
                                }
                            },
                            enabled = !busy,
                            label = { Text(lang.label) },
                            modifier = Modifier.fillMaxWidth(),
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun ThemeScreen(modifier: Modifier, repository: JapyRepository, onBack: () -> Unit) {
    var busy by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()
    val (controls, setControls) = rememberControlsState(repository, snackbar)

    SubScaffold(title = "Interface theme", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        val current = controls
        if (current == null) {
            Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) { CircularProgressIndicator() }
            return@SubScaffold
        }
        Column(Modifier.fillMaxSize().padding(padding).padding(16.dp)) {
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    for (theme in current.themes) {
                        FilterChip(
                            selected = current.theme == theme.key,
                            onClick = {
                                busy = true
                                scope.launch {
                                    when (val result = repository.runControlsAction("set-theme", mapOf("theme" to theme.key))) {
                                        is ApiResult.Success -> setControls(result.value)
                                        is ApiResult.Failure -> snackbar.showSnackbar(result.message)
                                    }
                                    busy = false
                                }
                            },
                            enabled = !busy,
                            label = { Text(theme.label) },
                            modifier = Modifier.fillMaxWidth(),
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun ScriptsScreen(modifier: Modifier, repository: JapyRepository, official: Boolean, onBack: () -> Unit) {
    var busy by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()
    val (controls, _) = rememberControlsState(repository, snackbar)

    SubScaffold(title = if (official) "Official scripts" else "Custom scripts", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        val current = controls
        if (current == null) {
            Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) { CircularProgressIndicator() }
            return@SubScaffold
        }
        val scripts = if (official) current.officialScripts else current.customScripts
        Column(Modifier.fillMaxSize().padding(padding)) {
            if (official) {
                Text(
                    "Downloaded from the japyscope/scripts repository and checksum-verified before running.",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    modifier = Modifier.padding(16.dp, 12.dp, 16.dp, 0.dp),
                )
            }
            if (scripts.isEmpty()) {
                EmptyScriptsHint(
                    if (official) "No official scripts available right now." else "No custom scripts found on the device.",
                )
            } else {
                LazyColumn(contentPadding = PaddingValues(16.dp)) {
                    items(scripts) { name ->
                        ScriptRow(
                            name = name,
                            enabled = !busy,
                            onRun = {
                                busy = true
                                val action = if (official) "run-official-script" else "run-custom-script"
                                scope.launch {
                                    when (val result = repository.runControlsAction(action, mapOf("name" to name))) {
                                        is ApiResult.Success -> snackbar.showSnackbar("Running $name…")
                                        is ApiResult.Failure -> snackbar.showSnackbar(result.message)
                                    }
                                    busy = false
                                }
                            },
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun ScriptRow(name: String, enabled: Boolean, onRun: () -> Unit) {
    Card(Modifier.fillMaxWidth().padding(vertical = 4.dp)) {
        Row(
            Modifier.fillMaxWidth().padding(12.dp),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(name, modifier = Modifier.weight(1f))
            Spacer(Modifier.width(8.dp))
            OutlinedButton(onClick = onRun, enabled = enabled) { Text("Run") }
        }
    }
}

@Composable
private fun EmptyScriptsHint(text: String) {
    Text(
        text,
        style = MaterialTheme.typography.bodySmall,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
        modifier = Modifier.padding(16.dp),
    )
}

@Composable
private fun SystemScreen(modifier: Modifier, repository: JapyRepository, onBack: () -> Unit) {
    var system by remember { mutableStateOf<SystemState?>(null) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()

    suspend fun refresh() {
        when (val result = repository.fetchSystem()) {
            is ApiResult.Success -> system = result.value
            is ApiResult.Failure -> snackbar.showSnackbar(result.message)
        }
    }
    LaunchedEffect(Unit) { refresh() }

    SubScaffold(title = "System", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        val current = system
        if (current == null) {
            Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) { CircularProgressIndicator() }
            return@SubScaffold
        }
        LazyColumn(Modifier.fillMaxSize().padding(padding), contentPadding = PaddingValues(16.dp)) {
            item {
                SystemSection(
                    system = current,
                    repository = repository,
                    onRefresh = { scope.launch { refresh() } },
                    onMessage = { message -> scope.launch { snackbar.showSnackbar(message) } },
                )
            }
        }
    }
}

@Composable
private fun SystemSection(
    system: SystemState,
    repository: JapyRepository,
    onRefresh: () -> Unit,
    onMessage: (String) -> Unit,
) {
    val scope = rememberCoroutineScope()
    var confirmAction by remember { mutableStateOf<Pair<String, String>?>(null) }
    var secondarySsid by remember(system) { mutableStateOf(system.secondarySsid) }
    var secondaryPassword by remember { mutableStateOf("") }
    var mountWifiHost by remember(system) { mutableStateOf(system.mountWifiHost) }

    fun run(action: String, params: Map<String, String> = emptyMap()) {
        scope.launch {
            when (val result = repository.runSystemAction(action, params)) {
                is ApiResult.Success -> { onMessage(result.value); onRefresh() }
                is ApiResult.Failure -> onMessage(result.message)
            }
        }
    }

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp)) {
            Text("Wi-Fi networks", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)
            Spacer(Modifier.height(4.dp))
            Text("Primary (${if (system.activeSlot == "primary") "active" else "standby"}): ${system.primarySsid.ifBlank { "not set up through this device" }}")
            Text("Secondary (${if (system.activeSlot == "secondary") "active" else "standby"}): ${system.secondarySsid.ifBlank { "not configured" }}")
            Spacer(Modifier.height(8.dp))
            OutlinedTextField(
                value = secondarySsid, onValueChange = { secondarySsid = it },
                label = { Text("Secondary SSID") }, singleLine = true, modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            OutlinedTextField(
                value = secondaryPassword, onValueChange = { secondaryPassword = it },
                label = { Text("Secondary password") }, singleLine = true,
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                visualTransformation = PasswordVisualTransformation(),
                modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            Button(
                onClick = { run("configure-wifi-secondary", mapOf("ssid" to secondarySsid, "password" to secondaryPassword)) },
                modifier = Modifier.fillMaxWidth(),
            ) { Text("Save secondary network") }
        }
    }
    Spacer(Modifier.height(8.dp))

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp)) {
            Text("Mount WiFi (SynScan)", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)
            Spacer(Modifier.height(4.dp))
            OutlinedTextField(
                value = mountWifiHost, onValueChange = { mountWifiHost = it },
                label = { Text("Mount WiFi IP") }, singleLine = true, modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            Button(onClick = { run("configure-mount-wifi", mapOf("mount_wifi_host" to mountWifiHost)) }, modifier = Modifier.fillMaxWidth()) {
                Text("Save mount WiFi")
            }
        }
    }
    Spacer(Modifier.height(8.dp))

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp)) {
            Text("Service control", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)
            Spacer(Modifier.height(8.dp))
            OutlinedButton(onClick = { run("restart-controller") }, modifier = Modifier.fillMaxWidth()) { Text("Restart controller service") }
            Spacer(Modifier.height(8.dp))
            OutlinedButton(
                onClick = { confirmAction = "restart-indi" to "Restart the INDI server? The mount connection drops for a few seconds." },
                modifier = Modifier.fillMaxWidth(),
            ) { Text("Restart INDI") }
            Spacer(Modifier.height(8.dp))
            OutlinedButton(onClick = { run("wifi-setup") }, modifier = Modifier.fillMaxWidth()) { Text("Restart Wi-Fi setup") }
        }
    }
    Spacer(Modifier.height(8.dp))

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp)) {
            Text("Software update", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)
            Spacer(Modifier.height(4.dp))
            Text(
                "Checks GitHub for a newer JapyScope release and installs it; the controller and Web UI restart automatically.",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            Spacer(Modifier.height(8.dp))
            Button(
                onClick = { confirmAction = "update-now" to "Check for and install a JapyScope update now?" },
                modifier = Modifier.fillMaxWidth(),
            ) { Text("Check for update now") }
        }
    }
    Spacer(Modifier.height(8.dp))

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp)) {
            Text("Power management", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)
            Spacer(Modifier.height(8.dp))
            Button(
                onClick = { confirmAction = "reboot" to "Reboot the Raspberry Pi?" },
                colors = ButtonDefaults.buttonColors(containerColor = MaterialTheme.colorScheme.error),
                modifier = Modifier.fillMaxWidth(),
            ) { Text("Reboot Raspberry Pi") }
            Spacer(Modifier.height(8.dp))
            Button(
                onClick = { confirmAction = "poweroff" to "Power off the Raspberry Pi completely?" },
                colors = ButtonDefaults.buttonColors(containerColor = MaterialTheme.colorScheme.error),
                modifier = Modifier.fillMaxWidth(),
            ) { Text("Power off Raspberry Pi") }
        }
    }

    confirmAction?.let { (action, message) ->
        AlertDialog(
            onDismissRequest = { confirmAction = null },
            title = { Text("Confirm") },
            text = { Text(message) },
            confirmButton = { TextButton(onClick = { confirmAction = null; run(action) }) { Text("Confirm") } },
            dismissButton = { TextButton(onClick = { confirmAction = null }) { Text("Cancel") } },
        )
    }
}
