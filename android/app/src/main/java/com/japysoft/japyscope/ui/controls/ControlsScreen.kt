package com.japysoft.japyscope.ui.controls

import android.Manifest
import android.content.pm.PackageManager
import androidx.activity.compose.BackHandler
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
import androidx.compose.material.icons.filled.Link
import androidx.compose.material.icons.filled.SystemUpdate
import androidx.compose.material.icons.filled.Wifi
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
import androidx.compose.material3.Checkbox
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
import com.japysoft.japyscope.data.api.SettingsNumberField
import com.japysoft.japyscope.data.api.formatCoordinate
import com.japysoft.japyscope.data.api.SystemState
import com.japysoft.japyscope.data.requestCurrentLocation
import com.japysoft.japyscope.ui.LoadingOrError
import com.japysoft.japyscope.ui.NumberSettingField
import com.japysoft.japyscope.ui.update.UpdateController
import com.japysoft.japyscope.ui.update.UpdateStep
import kotlinx.coroutines.launch

/** Controls tab: a menu mirroring the hand controller's own on-device Menu
 * (Location, Display language, Interface theme, maintenance scripts) plus
 * Reconnect mount, Network (Wi-Fi) and Updates -- moved here from the
 * Settings tab, since these are one-off actions, not settings saved
 * together. Service restarts and power live in More > Power & services. Deliberately excludes Sudo Password (no reason to make it
 * reachable from a phone that stays logged in), and anything that's only
 * ever controller-process-local runtime state with no Web UI/API handle at
 * all: Alignment and Park (mount motion, out of scope here same as
 * before), Backlight, mount interface/Bluetooth pairing ("Connection"),
 * Wi-Fi access code, and Time Sync (status-only, nothing to control). */
@Composable
fun ControlsScreen(modifier: Modifier = Modifier, repository: JapyRepository, updateController: UpdateController) {
    var destination by remember { mutableStateOf<ControlsDestination>(ControlsDestination.Menu) }
    // System Back leaves a sub-screen instead of the whole app.
    BackHandler(enabled = destination != ControlsDestination.Menu) { destination = ControlsDestination.Menu }

    when (destination) {
        ControlsDestination.Menu -> ControlsMenu(modifier = modifier, repository = repository, onNavigate = { destination = it })
        ControlsDestination.Location -> LocationScreen(modifier = modifier, repository = repository, onBack = { destination = ControlsDestination.Menu })
        ControlsDestination.Language -> LanguageScreen(modifier = modifier, repository = repository, onBack = { destination = ControlsDestination.Menu })
        ControlsDestination.Theme -> ThemeScreen(modifier = modifier, repository = repository, onBack = { destination = ControlsDestination.Menu })
        ControlsDestination.CustomScripts -> ScriptsScreen(
            modifier = modifier, repository = repository, official = false, onBack = { destination = ControlsDestination.Menu },
        )
        ControlsDestination.OfficialScripts -> ScriptsScreen(
            modifier = modifier, repository = repository, official = true, onBack = { destination = ControlsDestination.Menu },
        )
        ControlsDestination.Network -> NetworkScreen(modifier = modifier, repository = repository, onBack = { destination = ControlsDestination.Menu })
        ControlsDestination.Updates -> UpdatesScreen(modifier = modifier, controller = updateController, onBack = { destination = ControlsDestination.Menu })
    }
}

private sealed interface ControlsDestination {
    data object Menu : ControlsDestination
    data object Location : ControlsDestination
    data object Language : ControlsDestination
    data object Theme : ControlsDestination
    data object CustomScripts : ControlsDestination
    data object OfficialScripts : ControlsDestination
    data object Network : ControlsDestination
    data object Updates : ControlsDestination
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun ControlsMenu(modifier: Modifier, repository: JapyRepository, onNavigate: (ControlsDestination) -> Unit) {
    var confirmReconnect by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()

    Scaffold(modifier = modifier, topBar = { TopAppBar(title = { Text("Controls") }) }, snackbarHost = { SnackbarHost(snackbar) }) { padding ->
        Column(Modifier.padding(padding).verticalScroll(rememberScrollState())) {
            MenuRow(Icons.Default.Link, "Reconnect mount", "Restarts the INDI server; the controller reconnects the mount on its own") { confirmReconnect = true }
            MenuRow(Icons.Default.LocationOn, "Location", "Latitude, longitude, elevation, timezone") { onNavigate(ControlsDestination.Location) }
            MenuRow(Icons.Default.Language, "Display language", "The hand controller's own e-ink screen") { onNavigate(ControlsDestination.Language) }
            MenuRow(Icons.Default.Palette, "Interface theme", null) { onNavigate(ControlsDestination.Theme) }
            MenuRow(Icons.Default.Code, "Custom scripts", "Found in the device's custom scripts folder") { onNavigate(ControlsDestination.CustomScripts) }
            MenuRow(Icons.Default.CloudDownload, "Official scripts", "From the japyscope/scripts repository") { onNavigate(ControlsDestination.OfficialScripts) }
            MenuRow(Icons.Default.Wifi, "Network", "Wi-Fi networks and the mount's own WiFi") { onNavigate(ControlsDestination.Network) }
            MenuRow(Icons.Default.SystemUpdate, "Updates", "Check for and install a JapyScope update") { onNavigate(ControlsDestination.Updates) }
        }
    }

    if (confirmReconnect) {
        AlertDialog(
            onDismissRequest = { confirmReconnect = false },
            title = { Text("Reconnect mount?") },
            text = { Text("Restart the INDI server? The mount connection drops for a few seconds.") },
            confirmButton = {
                TextButton(onClick = {
                    confirmReconnect = false
                    scope.launch {
                        when (val result = repository.runSystemAction("restart-indi")) {
                            is ApiResult.Success -> snackbar.showSnackbar("Reconnecting mount…")
                            is ApiResult.Failure -> snackbar.showSnackbar(result.message)
                        }
                    }
                }) { Text("Reconnect") }
            },
            dismissButton = { TextButton(onClick = { confirmReconnect = false }) { Text("Cancel") } },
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
    var loadError by remember { mutableStateOf<String?>(null) }
    var attempt by remember { mutableStateOf(0) }
    var saving by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()

    LaunchedEffect(attempt) {
        loadError = null
        when (val result = repository.fetchSettings()) {
            is ApiResult.Success -> settings = result.value
            is ApiResult.Failure -> loadError = result.message
        }
    }

    SubScaffold(title = "Location", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        val current = settings
        if (current == null) {
            LoadingOrError(loadError, onRetry = { attempt++ }, modifier = Modifier.padding(padding))
            return@SubScaffold
        }
        var draft by remember(current) { mutableStateOf(current) }

        Column(Modifier.fillMaxSize().padding(padding).padding(16.dp).verticalScroll(rememberScrollState())) {
            LocationFields(draft = draft, onDraftChange = { change -> draft = change(draft) })
            Spacer(Modifier.height(16.dp))
            Button(
                onClick = {
                    saving = true
                    val sent = draft
                    scope.launch {
                        // Only the fields edited here are sent, so settings changed elsewhere
                        // since this screen loaded are left alone.
                        val message = when (val result = repository.saveSettings(sent, current)) {
                            is ApiResult.Success -> {
                                // The saved values are the new baseline: otherwise editing a field
                                // back to its original value would be treated as "unchanged" and
                                // never sent, while the server keeps the intermediate one.
                                settings = sent
                                "Location saved."
                            }
                            is ApiResult.Failure -> result.message
                        }
                        saving = false
                        // showSnackbar() suspends until it times out; don't hold the button behind it.
                        scope.launch { snackbar.showSnackbar(message) }
                    }
                },
                enabled = !saving && listOf(
                    SettingsNumberField.LATITUDE to draft.latitude,
                    SettingsNumberField.LONGITUDE to draft.longitude,
                    SettingsNumberField.ELEVATION_M to draft.elevationM,
                ).all { (field, value) -> field.error(value) == null },
                modifier = Modifier.fillMaxWidth(),
            ) { Text(if (saving) "Saving…" else "Save location") }
        }
    }
}

@Composable
private fun LocationFields(draft: AppSettings, onDraftChange: ((AppSettings) -> AppSettings) -> Unit) {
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
                // Applied to the draft as it is now: the fix can take a while and the user may have
                // edited other fields meanwhile.
                onDraftChange { latest ->
                    latest.copy(
                        latitude = formatCoordinate(location.latitude),
                        longitude = formatCoordinate(location.longitude),
                        elevationM = if (location.hasAltitude()) location.altitude.toInt().toString() else latest.elevationM,
                    )
                }
            }
        }
    }

    val permissionLauncher = rememberLauncherForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { results ->
        if (results.values.any { it }) fetchLocation() else locationError = "Location permission denied."
    }

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp)) {
            NumberSettingField(
                field = SettingsNumberField.LATITUDE,
                value = draft.latitude, onValueChange = { onDraftChange { d -> d.copy(latitude = it) } },
                label = "Latitude", modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            NumberSettingField(
                field = SettingsNumberField.LONGITUDE,
                value = draft.longitude, onValueChange = { onDraftChange { d -> d.copy(longitude = it) } },
                label = "Longitude", modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            NumberSettingField(
                field = SettingsNumberField.ELEVATION_M,
                value = draft.elevationM, onValueChange = { onDraftChange { d -> d.copy(elevationM = it) } },
                label = "Elevation (m)", modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            OutlinedTextField(
                value = draft.timezone, onValueChange = { onDraftChange { d -> d.copy(timezone = it) } },
                label = { Text("Timezone (e.g. Europe/Madrid)") }, singleLine = true, modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            OutlinedButton(onClick = {
                val granted = listOf(Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION)
                    .any { ContextCompat.checkSelfPermission(context, it) == PackageManager.PERMISSION_GRANTED }
                if (granted) {
                    fetchLocation()
                } else {
                    permissionLauncher.launch(
                        arrayOf(Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION),
                    )
                }
            }) { Text("📍 Use this device's location") }
            if (locationError != null) {
                Spacer(Modifier.height(4.dp))
                Text(locationError!!, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
            }
        }
    }
}

/** The fetched controls payload plus what a screen needs to recover from a failed first fetch. */
private data class ControlsLoad(
    val controls: ControlsState?,
    val set: (ControlsState) -> Unit,
    val error: String?,
    val retry: () -> Unit,
)

@Composable
private fun rememberControlsState(repository: JapyRepository, includeOfficialScripts: Boolean = false): ControlsLoad {
    var controls by remember { mutableStateOf<ControlsState?>(null) }
    var error by remember { mutableStateOf<String?>(null) }
    var attempt by remember { mutableStateOf(0) }
    LaunchedEffect(attempt) {
        error = null
        when (val result = repository.fetchControls(includeOfficialScripts)) {
            is ApiResult.Success -> controls = result.value
            is ApiResult.Failure -> error = result.message
        }
    }
    return ControlsLoad(controls, { controls = it }, error, { attempt++ })
}

@Composable
private fun LanguageScreen(modifier: Modifier, repository: JapyRepository, onBack: () -> Unit) {
    var busy by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()
    val (controls, setControls, controlsError, retryControls) = rememberControlsState(repository)

    SubScaffold(title = "Display language", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        val current = controls
        if (current == null) {
            LoadingOrError(controlsError, onRetry = retryControls, modifier = Modifier.padding(padding))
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
    val (controls, setControls, controlsError, retryControls) = rememberControlsState(repository)

    SubScaffold(title = "Interface theme", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        val current = controls
        if (current == null) {
            LoadingOrError(controlsError, onRetry = retryControls, modifier = Modifier.padding(padding))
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
    val (controls, _, controlsError, retryControls) = rememberControlsState(repository, includeOfficialScripts = official)

    SubScaffold(title = if (official) "Official scripts" else "Custom scripts", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        val current = controls
        if (current == null) {
            LoadingOrError(controlsError, onRetry = retryControls, modifier = Modifier.padding(padding))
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
                                    val message = when (val result = repository.runControlsAction(action, mapOf("name" to name))) {
                                        is ApiResult.Success -> "Running $name…"
                                        is ApiResult.Failure -> result.message
                                    }
                                    busy = false
                                    scope.launch { snackbar.showSnackbar(message) }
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
private fun NetworkScreen(modifier: Modifier, repository: JapyRepository, onBack: () -> Unit) {
    var system by remember { mutableStateOf<SystemState?>(null) }
    var loadError by remember { mutableStateOf<String?>(null) }
    var attempt by remember { mutableStateOf(0) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()

    suspend fun refresh() {
        when (val result = repository.fetchSystem()) {
            is ApiResult.Success -> { system = result.value; loadError = null }
            // Before the first success the screen itself shows the error and a Retry button;
            // afterwards the data on screen stays and the failure is a snackbar.
            is ApiResult.Failure -> if (system == null) loadError = result.message else snackbar.showSnackbar(result.message)
        }
    }
    LaunchedEffect(attempt) { refresh() }

    SubScaffold(title = "Network", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        val current = system
        if (current == null) {
            LoadingOrError(loadError, onRetry = { loadError = null; attempt++ }, modifier = Modifier.padding(padding))
            return@SubScaffold
        }
        var secondarySsid by remember(current) { mutableStateOf(current.secondarySsid) }
        var secondaryPassword by remember { mutableStateOf("") }
        var mountWifiHost by remember(current) { mutableStateOf(current.mountWifiHost) }

        fun run(action: String, params: Map<String, String>) {
            scope.launch {
                when (val result = repository.runSystemAction(action, params)) {
                    is ApiResult.Success -> { scope.launch { snackbar.showSnackbar(result.value) }; refresh() }
                    is ApiResult.Failure -> scope.launch { snackbar.showSnackbar(result.message) }
                }
            }
        }

        Column(Modifier.fillMaxSize().padding(padding).padding(16.dp).verticalScroll(rememberScrollState())) {
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(12.dp)) {
                    Text("Wi-Fi networks", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)
                    Spacer(Modifier.height(4.dp))
                    Text("Primary (${if (current.activeSlot == "primary") "active" else "standby"}): ${current.primarySsid.ifBlank { "not set up through this device" }}")
                    Text("Secondary (${if (current.activeSlot == "secondary") "active" else "standby"}): ${current.secondarySsid.ifBlank { "not configured" }}")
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
        }
    }
}

@Composable
private fun UpdatesScreen(modifier: Modifier, controller: UpdateController, onBack: () -> Unit) {
    val snackbar = remember { SnackbarHostState() }
    var selected by remember { mutableStateOf(UpdateStep.entries.toSet()) }
    var confirm by remember { mutableStateOf(false) }

    SubScaffold(title = "Updates", onBack = onBack, modifier = modifier, snackbar = snackbar) { padding ->
        Column(Modifier.fillMaxSize().padding(padding).padding(16.dp)) {
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(12.dp)) {
                    Text("Select the upgrade scope", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)
                    Spacer(Modifier.height(4.dp))
                    Text(
                        "Steps run in this order. The controller and Web UI restart when the JapyScope firmware is installed.",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    Spacer(Modifier.height(8.dp))
                    for (step in UpdateStep.entries) {
                        Row(
                            Modifier.fillMaxWidth().clickable(enabled = !controller.running) {
                                selected = if (step in selected) selected - step else selected + step
                            },
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Checkbox(
                                checked = step in selected,
                                onCheckedChange = null,
                                enabled = !controller.running,
                            )
                            Spacer(Modifier.width(8.dp))
                            Text(step.title)
                        }
                    }
                    Spacer(Modifier.height(8.dp))
                    if (controller.running) {
                        Button(onClick = { controller.expand() }, modifier = Modifier.fillMaxWidth()) { Text("Show progress") }
                    } else {
                        Button(
                            onClick = { confirm = true },
                            enabled = selected.isNotEmpty(),
                            modifier = Modifier.fillMaxWidth(),
                        ) { Text("Start update") }
                    }
                }
            }
        }
    }

    if (confirm) {
        AlertDialog(
            onDismissRequest = { confirm = false },
            title = { Text("Start update?") },
            text = { Text(UpdateStep.entries.filter { it in selected }.joinToString("\n") { "• ${it.title}" }) },
            confirmButton = {
                TextButton(onClick = {
                    confirm = false
                    controller.start(selected)
                }) { Text("Start") }
            },
            dismissButton = { TextButton(onClick = { confirm = false }) { Text("Cancel") } },
        )
    }
}
