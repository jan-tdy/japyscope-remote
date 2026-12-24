package com.japysoft.japyscope.ui.more.connectors

import android.annotation.SuppressLint
import android.view.ViewGroup
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import com.japysoft.japyscope.ui.rememberIsStarted
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.data.api.DEFAULT_VISUAL_ASTRO_WEB_URL
import com.japysoft.japyscope.data.api.VisualAstroState
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

/* Visual Astro's own web app is loaded in an embedded WebView (see [EmbeddedWebView]) rather
 * than handed to an external browser, so pairing doesn't background this app into a second,
 * heavier process that Android can kill for memory under pressure. Its address comes from the
 * device ([VisualAstroState.webUrl]), because the device decides which backend it pairs with. */

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ConnectorsScreen(modifier: Modifier = Modifier, repository: JapyRepository, onBack: () -> Unit) {
    var state by remember { mutableStateOf<VisualAstroState?>(null) }
    var pairingCode by remember { mutableStateOf<String?>(null) }
    var remaining by remember { mutableIntStateOf(0) }
    var starting by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    var showEmbeddedVisualAstro by remember { mutableStateOf(false) }
    var showOutbox by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    suspend fun refresh() {
        when (val result = repository.fetchConnectors()) {
            is ApiResult.Success -> {
                state = result.value
                error = null
                if (result.value.code != null) { pairingCode = result.value.code; remaining = result.value.remainingSeconds }
            }
            is ApiResult.Failure -> error = result.message
        }
    }

    LaunchedEffect(Unit) { refresh() }

    LaunchedEffect(pairingCode) { if (pairingCode == null) showEmbeddedVisualAstro = false }

    val started = rememberIsStarted()
    DisposableEffect(pairingCode, started) {
        val job = scope.launch {
            while (pairingCode != null && started) {
                delay(3000)
                when (val result = repository.pollVisualAstroPairing()) {
                    is ApiResult.Success -> if (result.value != "pending") {
                        pairingCode = null
                        refresh()
                    }
                    is ApiResult.Failure -> error = result.message
                }
            }
        }
        onDispose { job.cancel() }
    }

    DisposableEffect(pairingCode) {
        val job = scope.launch {
            while (pairingCode != null && remaining > 0) {
                delay(1000)
                remaining -= 1
            }
        }
        onDispose { job.cancel() }
    }

    if (showEmbeddedVisualAstro) {
        // Its own full-screen window: inside the list, the WebView took every scroll gesture.
        Dialog(
            onDismissRequest = { showEmbeddedVisualAstro = false },
            properties = DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = true),
        ) {
            Surface(Modifier.fillMaxSize()) {
                Column(Modifier.fillMaxSize()) {
                    Row(Modifier.fillMaxWidth().padding(8.dp), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                        Text("Visual Astro  ·  code ${pairingCode ?: ""}", fontWeight = FontWeight.SemiBold, modifier = Modifier.padding(start = 8.dp))
                        TextButton(onClick = { showEmbeddedVisualAstro = false }) { Text("Close") }
                    }
                    EmbeddedWebView(url = state?.webUrl ?: DEFAULT_VISUAL_ASTRO_WEB_URL, modifier = Modifier.fillMaxSize())
                }
            }
        }
    }

    Scaffold(
        modifier = modifier,
        topBar = {
            TopAppBar(
                title = { Text("Connectors") },
                navigationIcon = { IconButton(onClick = onBack) { Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back") } },
            )
        },
    ) { padding ->
        val current = state
        if (current == null && error == null) {
            Box(Modifier.fillMaxSize().padding(padding), Alignment.Center) { CircularProgressIndicator() }
            return@Scaffold
        }

        LazyColumn(Modifier.fillMaxSize().padding(padding), contentPadding = PaddingValues(16.dp)) {
            item {
                Text(
                    "Manage external applications and API access.",
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                Spacer(Modifier.height(12.dp))
            }

            if (current != null) {
                item {
                    ConnectorCard(badge = "VA", badgeColor = Color(0xFF6F42A8)) {
                        Column(Modifier.weight(1f)) {
                            Text("Visual Astro", fontWeight = FontWeight.SemiBold)
                            Text(
                                text = when {
                                    current.authFailed -> "Visual Astro no longer accepts this device's link. Disconnect and connect again."
                                    current.linked -> "Connected — observing events are queued here and uploaded automatically."
                                    else -> "Send observed objects from the telescope to Visual Astro's JapyScope tab."
                                },
                                style = MaterialTheme.typography.bodySmall,
                            )
                            if (current.queued > 0) {
                                Text(
                                    text = "${current.queued} event${if (current.queued == 1) "" else "s"} queued, not yet uploaded.",
                                    style = MaterialTheme.typography.bodySmall,
                                )
                                TextButton(onClick = { showOutbox = !showOutbox }) {
                                    Text(if (showOutbox) "Hide outbox" else "Show outbox")
                                }
                            }
                        }
                        if (current.linked) {
                            OutlinedButton(onClick = {
                                scope.launch {
                                    val result = repository.disconnectVisualAstro()
                                    if (result is ApiResult.Success) pairingCode = null
                                    refresh()
                                    if (result is ApiResult.Failure) error = result.message
                                }
                            }) { Text("Disconnect") }
                        } else if (pairingCode == null) {
                            Button(
                                enabled = !starting,
                                onClick = {
                                    starting = true
                                    scope.launch {
                                        when (val result = repository.startVisualAstroPairing()) {
                                            is ApiResult.Success -> { pairingCode = result.value.first; remaining = result.value.second }
                                            is ApiResult.Failure -> error = result.message
                                        }
                                        starting = false
                                    }
                                },
                            ) { Text("Connect") }
                        }
                    }
                    if (current.queued > 0 && showOutbox) {
                        Spacer(Modifier.height(4.dp))
                        Card(Modifier.fillMaxWidth()) {
                            Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                                for (event in current.queuedEvents) {
                                    Text(
                                        "${event.objectName.ifBlank { "Unnamed target" }} — ${formatEventTime(event.endedAt)}",
                                        style = MaterialTheme.typography.bodySmall,
                                    )
                                }
                                if (current.queued > current.queuedEvents.size) {
                                    Text(
                                        "…and ${current.queued - current.queuedEvents.size} more",
                                        style = MaterialTheme.typography.bodySmall,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                                    )
                                }
                            }
                        }
                    }
                    if (!current.linked && pairingCode != null) {
                        Spacer(Modifier.height(4.dp))
                        Card(Modifier.fillMaxWidth()) {
                            Column(Modifier.padding(16.dp), horizontalAlignment = Alignment.CenterHorizontally) {
                                Text("Enter this code in Visual Astro → Settings → link telescope:")
                                Spacer(Modifier.height(8.dp))
                                Text(pairingCode ?: "", fontSize = 28.sp, fontWeight = FontWeight.Bold)
                                Spacer(Modifier.height(4.dp))
                                Text(
                                    if (remaining > 0) "Expires in ${remaining / 60}:${(remaining % 60).toString().padStart(2, '0')}"
                                    else "Expired — tap Connect to try again.",
                                    style = MaterialTheme.typography.bodySmall,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                                )
                                Spacer(Modifier.height(8.dp))
                                TextButton(onClick = { showEmbeddedVisualAstro = !showEmbeddedVisualAstro }) {
                                    Text(if (showEmbeddedVisualAstro) "Hide Visual Astro" else "Open Visual Astro here")
                                }
                            }
                        }
                    }
                    Spacer(Modifier.height(8.dp))
                }

                item {
                    ConnectorCard(badge = "HA", badgeColor = Color(0xFF41BDF0)) {
                        Column(Modifier.weight(1f)) {
                            Text("Home Assistant", fontWeight = FontWeight.SemiBold)
                            Text(
                                "Control your telescope from Home Assistant via JapyScope Remote. Useful even for automations.",
                                style = MaterialTheme.typography.bodySmall,
                            )
                            Spacer(Modifier.height(8.dp))
                            Text(
                                "Install the INDI Client integration via HACS, then add this device using its IP address:",
                                style = MaterialTheme.typography.bodySmall,
                            )
                            Text(current.deviceIp, fontWeight = FontWeight.Bold)
                        }
                    }
                    Spacer(Modifier.height(8.dp))
                }

                item {
                    ConnectorCard(badge = "S", badgeColor = Color(0xFF2547B8)) {
                        Column(Modifier.weight(1f)) {
                            Text("Stellarium", fontWeight = FontWeight.SemiBold)
                            Text("Control the telescope from Stellarium through JapyScope Remote.", style = MaterialTheme.typography.bodySmall)
                        }
                        Text("Coming soon", style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                    Spacer(Modifier.height(8.dp))
                }
                item {
                    ConnectorCard(badge = "CC", badgeColor = Color(0xFFF0C23C)) {
                        Column(Modifier.weight(1f)) {
                            Text("CCDciel", fontWeight = FontWeight.SemiBold)
                            Text("Control the telescope from CCDciel through JapyScope Remote.", style = MaterialTheme.typography.bodySmall)
                        }
                        Text("Coming soon", style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                    Spacer(Modifier.height(8.dp))
                }
                item {
                    ConnectorCard(badge = "M", badgeColor = Color(0xFF2F353B)) {
                        Column(Modifier.weight(1f)) {
                            Text("MCP", fontWeight = FontWeight.SemiBold)
                            Text("Connect an AI client to JapyScope Remote.", style = MaterialTheme.typography.bodySmall)
                        }
                        Text("Coming soon", style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                }
            }

            if (error != null) {
                item {
                    Spacer(Modifier.height(12.dp))
                    Text(error!!, color = MaterialTheme.colorScheme.error)
                }
            }
        }
    }
}

private fun formatEventTime(epochSeconds: Double): String =
    java.text.DateFormat.getDateTimeInstance(java.text.DateFormat.SHORT, java.text.DateFormat.SHORT)
        .format(java.util.Date((epochSeconds * 1000).toLong()))

@Composable
private fun ConnectorCard(badge: String, badgeColor: Color, content: @Composable RowScope.() -> Unit) {
    Card(Modifier.fillMaxWidth()) {
        Row(Modifier.padding(12.dp), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Box(
                modifier = Modifier.size(40.dp).clip(CircleShape).background(badgeColor),
                contentAlignment = Alignment.Center,
            ) { Text(badge, color = Color.White, fontWeight = FontWeight.Bold) }
            content()
        }
    }
}

/** Visual Astro's web app, embedded in-app (never handed to an external browser -- see
 * [VisualAstroState.webUrl]). Keeps all navigation inside this same WebView instead of letting
 * the system open a separate browser for it. */
@SuppressLint("SetJavaScriptEnabled")
@Composable
private fun EmbeddedWebView(url: String, modifier: Modifier = Modifier) {
    AndroidView(
        modifier = modifier,
        factory = { context ->
            WebView(context).apply {
                layoutParams = ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
                settings.javaScriptEnabled = true
                settings.domStorageEnabled = true
                webViewClient = WebViewClient()
                loadUrl(url)
            }
        },
        // Hiding the pairing panel (or leaving this screen) removes this AndroidView from
        // composition; without this, the WebView's native resources would outlive it instead
        // of being freed right away -- the opposite of why this is embedded in the first place.
        onRelease = { webView ->
            webView.stopLoading()
            webView.destroy()
        },
    )
}
