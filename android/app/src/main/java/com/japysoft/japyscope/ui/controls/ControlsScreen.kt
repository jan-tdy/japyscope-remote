package com.japysoft.japyscope.ui.controls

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
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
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
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.ControlsState
import com.japysoft.japyscope.data.api.JapyRepository
import kotlinx.coroutines.launch

/** Controls tab: the hand controller's own physical-menu-only settings
 * (display language/theme, sudo password, maintenance scripts) that have
 * no other way to reach from the app. Deliberately excludes backlight and
 * Bluetooth/mount-interface switching (controller-process-only runtime
 * state webui/app.py has no handle on) and all mount motion, which stay
 * out of scope here. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ControlsScreen(modifier: Modifier = Modifier, repository: JapyRepository) {
    var controls by remember { mutableStateOf<ControlsState?>(null) }
    var busy by remember { mutableStateOf(false) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()

    suspend fun refresh() {
        when (val result = repository.fetchControls()) {
            is ApiResult.Success -> controls = result.value
            is ApiResult.Failure -> snackbar.showSnackbar(result.message)
        }
    }

    LaunchedEffect(Unit) { refresh() }

    fun run(action: String, params: Map<String, String> = emptyMap(), successMessage: String? = null) {
        busy = true
        scope.launch {
            when (val result = repository.runControlsAction(action, params)) {
                is ApiResult.Success -> {
                    controls = result.value
                    if (successMessage != null) snackbar.showSnackbar(successMessage)
                }
                is ApiResult.Failure -> snackbar.showSnackbar(result.message)
            }
            busy = false
        }
    }

    Scaffold(modifier = modifier, topBar = { TopAppBar(title = { Text("Controls") }) }, snackbarHost = { SnackbarHost(snackbar) }) { padding ->
        val current = controls
        if (current == null) {
            Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) { CircularProgressIndicator() }
            return@Scaffold
        }

        LazyColumn(Modifier.fillMaxSize().padding(padding), contentPadding = PaddingValues(16.dp)) {
            item { SectionTitle("Display language") }
            item {
                Text(
                    "Applies to the hand controller's own e-ink screen, not this app.",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                Spacer(Modifier.height(4.dp))
                Card(Modifier.fillMaxWidth()) {
                    Row(Modifier.padding(12.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        for (lang in current.languages) {
                            FilterChip(
                                selected = current.language == lang.code,
                                onClick = { run("set-language", mapOf("language" to lang.code)) },
                                enabled = !busy,
                                label = { Text(lang.label) },
                            )
                        }
                    }
                }
                Spacer(Modifier.height(16.dp))
            }

            item { SectionTitle("Interface theme") }
            item {
                Card(Modifier.fillMaxWidth()) {
                    Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        for (theme in current.themes) {
                            FilterChip(
                                selected = current.theme == theme.key,
                                onClick = { run("set-theme", mapOf("theme" to theme.key)) },
                                enabled = !busy,
                                label = { Text(theme.label) },
                                modifier = Modifier.fillMaxWidth(),
                            )
                        }
                    }
                }
                Spacer(Modifier.height(16.dp))
            }

            item { SectionTitle("Sudo password") }
            item {
                SudoPasswordSection(
                    isDefault = current.sudoPasswordIsDefault,
                    busy = busy,
                    onSet = { code -> run("set-sudo-password", mapOf("code" to code), "Sudo password updated.") },
                )
                Spacer(Modifier.height(16.dp))
            }

            item { SectionTitle("Custom scripts") }
            if (current.customScripts.isEmpty()) {
                item { EmptyScriptsHint("No custom scripts found on the device.") }
            } else {
                items(current.customScripts) { name ->
                    ScriptRow(name = name, enabled = !busy, onRun = { run("run-custom-script", mapOf("name" to name), "Running $name…") })
                }
            }
            item { Spacer(Modifier.height(16.dp)) }

            item { SectionTitle("Official scripts") }
            item {
                Text(
                    "Downloaded from the japyscope/scripts repository and checksum-verified before running.",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                Spacer(Modifier.height(4.dp))
            }
            if (current.officialScripts.isEmpty()) {
                item { EmptyScriptsHint("No official scripts available right now.") }
            } else {
                items(current.officialScripts) { name ->
                    ScriptRow(name = name, enabled = !busy, onRun = { run("run-official-script", mapOf("name" to name), "Running $name…") })
                }
            }
        }
    }
}

@Composable
private fun SudoPasswordSection(isDefault: Boolean, busy: Boolean, onSet: (String) -> Unit) {
    var code by remember { mutableStateOf("") }

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp)) {
            if (isDefault) {
                Text(
                    "Still using the random code generated at install. Set your own 4-digit code.",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.error,
                )
                Spacer(Modifier.height(8.dp))
            }
            OutlinedTextField(
                value = code,
                onValueChange = { if (it.length <= 4 && it.all(Char::isDigit)) code = it },
                label = { Text("New 4-digit code") },
                singleLine = true,
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword),
                visualTransformation = PasswordVisualTransformation(),
                modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(8.dp))
            Button(
                onClick = { val toSend = code; code = ""; onSet(toSend) },
                enabled = code.length == 4 && !busy,
                modifier = Modifier.fillMaxWidth(),
            ) { Text("Set sudo password") }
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
        modifier = Modifier.padding(vertical = 4.dp),
    )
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
