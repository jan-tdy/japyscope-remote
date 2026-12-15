package com.japysoft.japyscope.ui

import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import com.japysoft.japyscope.data.api.ApiClient
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.discovery.JapyDevice
import com.japysoft.japyscope.ui.login.LoginScreen
import com.japysoft.japyscope.ui.main.MainScaffold

private sealed interface ConnectedState {
    data object CheckingSession : ConnectedState
    data object NeedsLogin : ConnectedState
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

    LaunchedEffect(device) {
        state = if (repository.isAuthenticated()) ConnectedState.Ready else ConnectedState.NeedsLogin
    }

    when (state) {
        is ConnectedState.CheckingSession -> Box(Modifier.fillMaxSize(), Alignment.Center) {
            CircularProgressIndicator()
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
