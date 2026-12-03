package com.japysoft.japyscope.ui.settings

import android.Manifest
import android.content.pm.PackageManager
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
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Switch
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
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.AppSettings
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.data.api.SystemState
import com.japysoft.japyscope.data.requestCurrentLocation
import kotlinx.coroutines.launch

private val PARK_MODES = listOf("zenith", "home", "custom")

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SettingsScreen(modifier: Modifier = Modifier, repository: JapyRepository) {
    var settings by remember { mutableStateOf<AppSettings?>(null) }
    var system by remember { mutableStateOf<SystemState?>(null) }
    var saving by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()

    suspend fun refresh() {
        when (val result = repository.fetchSettings()) {
            is ApiResult.Success -> settings = result.value
            is ApiResult.Failure -> snackbar.showSnackbar(result.message)
        }
        when (val result = repository.fetchSystem()) {
            is ApiResult.Success -> system = result.value
            is ApiResult.Failure -> snackbar.showSnackbar(result.message)
        }
    }

    LaunchedEffect(Unit) { refresh() }

    val currentSettings = settings
    val currentSystem = system

    Scaffold(modifier = modifier, topBar = { TopAppBar(title = { Text("Settings") }) }, snackbarHost = { SnackbarHost(snackbar) }) { padding ->
        if (currentSettings == null || currentSystem == null) {
            Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) { CircularProgressIndicator() }
            return@Scaffold
        }

        var draft by remember(currentSettings) { mutableStateOf(currentSettings) }

        LazyColumn(Modifier.fillMaxSize().padding(padding), contentPadding = PaddingValues(16.dp)) {
            item { SectionTitle("Location") }
            item {
                LocationSection(draft = draft, onDraftChange = { draft = it })
                Spacer(Modifier.height(8.dp))
            }

            item { SectionTitle("Park configuration") }
            item {
                ParkSection(draft = draft, onDraftChange = { draft = it })
                Spacer(Modifier.height(8.dp))
            }

            item { SectionTitle("JapyScope → Visual Astro") }
            item {
                Card(Modifier.fillMaxWidth()) {
                    Column(Modifier.padding(12.dp)) {
                        Text(
                            "Minimum time tracking a target before it's queued as an observing event.",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                        Spacer(Modifier.height(8.dp))
                        OutlinedTextField(
                            value = draft.minDurationSeconds,
                            onValueChange = { draft = draft.copy(minDurationSeconds = it) },
                            label = { Text("Minimum tracked duration (s)") },
                            singleLine = true,
                        )
                    }
                }
                Spacer(Modifier.height(8.dp))
            }

            item { SectionTitle("Joystick (optional)") }
            item {
                Card(Modifier.fillMaxWidth()) {
                    Row(
                        Modifier.fillMaxWidth().padding(12.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Text("Joystick connected")
                        Switch(checked = draft.joystickEnabled, onCheckedChange = { draft = draft.copy(joystickEnabled = it) })
                    }
                }
                Spacer(Modifier.height(8.dp))
            }

            item { SectionTitle("Hardware bring-up") }
            item {
                Card(Modifier.fillMaxWidth()) {
                    Column(Modifier.padding(12.dp)) {
                        Text(
                            "Simulate a component instead of using real hardware. Restart the controller below after changing these.",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                        for (component in draft.hardwareComponents) {
                            Row(
                                Modifier.fillMaxWidth().padding(vertical = 4.dp),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Text("Simulate $component")
                                Switch(
                                    checked = draft.hardwareSim[component] == true,
                                    onCheckedChange = { checked ->
                                        draft = draft.copy(hardwareSim = draft.hardwareSim + (component to checked))
                                    },
                                )
                            }
                        }
                    }
                }
                Spacer(Modifier.height(16.dp))
            }

            item {
                Button(
                    onClick = {
                        saving = true
                        scope.launch {
                            when (val result = repository.saveSettings(draft)) {
                                is ApiResult.Success -> snackbar.showSnackbar("Settings saved.")
                                is ApiResult.Failure -> snackbar.showSnackbar(result.message)
                            }
                            refresh()
                            saving = false
                        }
                    },
                    enabled = !saving,
                    modifier = Modifier.fillMaxWidth(),
                ) { Text(if (saving) "Saving…" else "Save settings") }
                Spacer(Modifier.height(24.dp))
                HorizontalDivider()
                Spacer(Modifier.height(16.dp))
            }

            item { SectionTitle("System") }
            item {
                SystemSection(
                    system = currentSystem,
                    repository = repository,
                    onRefresh = { scope.launch { refresh() } },
                    onMessage = { message -> scope.launch { snackbar.showSnackbar(message) } },
                )
            }
        }
    }
}

@Composable
private fun LocationSection(draft: AppSettings, onDraftChange: (AppSettings) -> Unit) {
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
private fun ParkSection(draft: AppSettings, onDraftChange: (AppSettings) -> Unit) {
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp)) {
            Text("Park mode", style = MaterialTheme.typography.labelLarge)
            Spacer(Modifier.height(4.dp))
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for (mode in PARK_MODES) {
                    FilterChip(
                        selected = draft.parkMode == mode,
                        onClick = { onDraftChange(draft.copy(parkMode = mode)) },
                        label = { Text(mode.replaceFirstChar(Char::uppercase)) },
                    )
                }
            }
            Spacer(Modifier.height(8.dp))
            OutlinedTextField(
                value = draft.parkAlt, onValueChange = { onDraftChange(draft.copy(parkAlt = it)) },
                label = { Text("Custom park altitude (0-90)") }, singleLine = true, modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            OutlinedTextField(
                value = draft.parkAz, onValueChange = { onDraftChange(draft.copy(parkAz = it)) },
                label = { Text("Custom park azimuth (0-360)") }, singleLine = true, modifier = Modifier.fillMaxWidth(),
            )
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

@Composable
private fun SectionTitle(text: String) {
    Text(
        text = text,
        style = MaterialTheme.typography.titleMedium,
        fontWeight = FontWeight.SemiBold,
        modifier = Modifier.padding(top = 8.dp, bottom = 8.dp),
    )
}
