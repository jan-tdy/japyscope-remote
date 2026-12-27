package com.japysoft.japyscope.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import com.japysoft.japyscope.data.api.ApiClient
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.discovery.JapyDevice
import com.japysoft.japyscope.ui.login.LoginScreen
import com.japysoft.japyscope.ui.main.MainScaffold

private sealed interface ConnectedState {
    data object CheckingSession : ConnectedState
    data object NeedsLogin : ConnectedState
    data object Unreachable : ConnectedState
    data object Ready : ConnectedState
}

/** Owns the device's [ApiClient] (and so its login session) for as long as it stays connected,
 * and switches between the login screen and the main app shell based on that session. */
@Composable
fun ConnectedHost(device: JapyDevice, onSwitchDevice: () -> Unit) {
    val context = LocalContext.current
    val repository = remember(device) { JapyRepository(ApiClient(context, device.host, device.port)) }
    var state by remember(device) { mutableStateOf<ConnectedState>(ConnectedState.CheckingSession) }

    DisposableEffect(repository) {
        repository.onSessionExpired = { state = ConnectedState.NeedsLogin }
        onDispose { repository.onSessionExpired = null }
    }

    var checkAttempt by remember(device) { mutableIntStateOf(0) }
    LaunchedEffect(device, checkAttempt) {
        state = ConnectedState.CheckingSession
        // A failed check (device asleep, Wi-Fi hiccup) says nothing about the session, so it
        // must not send the user to the login screen and cost them a fresh access code.
        state = when (repository.isAuthenticated()) {
            true -> ConnectedState.Ready
            false -> ConnectedState.NeedsLogin
            null -> ConnectedState.Unreachable
        }
    }

    when (state) {
        is ConnectedState.CheckingSession -> Box(Modifier.fillMaxSize(), Alignment.Center) {
            CircularProgressIndicator()
        }

        is ConnectedState.Unreachable -> Column(
            Modifier.fillMaxSize().padding(24.dp),
            verticalArrangement = Arrangement.Center,
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            Text("Can't reach ${device.name}.")
            Button(onClick = { checkAttempt++ }, modifier = Modifier.padding(top = 16.dp)) { Text("Retry") }
            TextButton(onClick = onSwitchDevice) { Text("Switch device") }
        }

        is ConnectedState.NeedsLogin -> LoginScreen(
            deviceName = device.name,
            repository = repository,
            onSwitchDevice = onSwitchDevice,
            onLoggedIn = { state = ConnectedState.Ready },
        )

        is ConnectedState.Ready -> MainScaffold(
            device = device,
            repository = repository,
            onSwitchDevice = onSwitchDevice,
            onLoggedOut = { state = ConnectedState.NeedsLogin },
        )
    }

    AppUpdatePrompt(device)
}
