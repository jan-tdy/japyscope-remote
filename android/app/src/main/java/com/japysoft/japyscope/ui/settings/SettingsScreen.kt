package com.japysoft.japyscope.ui.settings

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
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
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
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.AppSettings
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.data.api.SettingsNumberField
import com.japysoft.japyscope.ui.LoadingOrError
import com.japysoft.japyscope.ui.NumberSettingField
import kotlinx.coroutines.launch

private val PARK_MODES = listOf("zenith", "home", "custom")

private val SETTINGS_TAB_FIELDS = listOf<Pair<SettingsNumberField, (AppSettings) -> String>>(
    SettingsNumberField.PARK_ALT to { it.parkAlt },
    SettingsNumberField.PARK_AZ to { it.parkAz },
    SettingsNumberField.MIN_DURATION_SECONDS to { it.minDurationSeconds },
)

/** Settings tab: values saved together with one Save button (park
 * configuration, the Visual Astro integration threshold, joystick/hardware
 * bring-up). Location, Wi-Fi and updates live on the Controls tab, and service
 * restarts and power under More > Power & services -- one-off actions, not
 * settings saved as a batch. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SettingsScreen(modifier: Modifier = Modifier, repository: JapyRepository) {
    var settings by remember { mutableStateOf<AppSettings?>(null) }
    var loadError by remember { mutableStateOf<String?>(null) }
    var attempt by remember { mutableStateOf(0) }
    var saving by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()

    suspend fun refresh() {
        when (val result = repository.fetchSettings()) {
            is ApiResult.Success -> { settings = result.value; loadError = null }
            // Before the first success the screen shows the error and a Retry button;
            // afterwards the data on screen stays and the failure is a snackbar.
            is ApiResult.Failure -> if (settings == null) loadError = result.message else scope.launch { snackbar.showSnackbar(result.message) }
        }
    }

    LaunchedEffect(attempt) { refresh() }

    val currentSettings = settings

    Scaffold(modifier = modifier, topBar = { TopAppBar(title = { Text("Settings") }) }, snackbarHost = { SnackbarHost(snackbar) }) { padding ->
        if (currentSettings == null) {
            LoadingOrError(loadError, onRetry = { loadError = null; attempt++ }, modifier = Modifier.padding(padding))
            return@Scaffold
        }

        var draft by remember(currentSettings) { mutableStateOf(currentSettings) }
        val draftValid = SETTINGS_TAB_FIELDS.all { (field, value) -> field.error(value(draft)) == null }

        LazyColumn(Modifier.fillMaxSize().padding(padding), contentPadding = PaddingValues(16.dp)) {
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
                        NumberSettingField(
                            field = SettingsNumberField.MIN_DURATION_SECONDS,
                            value = draft.minDurationSeconds,
                            onValueChange = { draft = draft.copy(minDurationSeconds = it) },
                            label = "Minimum tracked duration (s)",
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
                            "Simulate a component instead of using real hardware. Restart the controller (More > Power & services) after changing these.",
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
                        val sent = draft
                        scope.launch {
                            val message = when (val result = repository.saveSettings(sent, currentSettings)) {
                                is ApiResult.Success -> {
                                    // New baseline even if the refresh below fails, so a field edited
                                    // back to its old value is still sent next time.
                                    settings = sent
                                    "Settings saved."
                                }
                                is ApiResult.Failure -> result.message
                            }
                            refresh()
                            saving = false
                            // showSnackbar() suspends until it times out; don't hold the button behind it.
                            scope.launch { snackbar.showSnackbar(message) }
                        }
                    },
                    enabled = !saving && draftValid,
                    modifier = Modifier.fillMaxWidth(),
                ) { Text(if (saving) "Saving…" else "Save settings") }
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
            NumberSettingField(
                field = SettingsNumberField.PARK_ALT,
                value = draft.parkAlt, onValueChange = { onDraftChange(draft.copy(parkAlt = it)) },
                label = "Custom park altitude (0-90)", modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            NumberSettingField(
                field = SettingsNumberField.PARK_AZ,
                value = draft.parkAz, onValueChange = { onDraftChange(draft.copy(parkAz = it)) },
                label = "Custom park azimuth (0-360)", modifier = Modifier.fillMaxWidth(),
            )
        }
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
