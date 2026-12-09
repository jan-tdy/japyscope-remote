package com.japysoft.japyscope.ui.more

import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.detectHorizontalDragGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.ArrowForward
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.JapyRepository
import kotlinx.coroutines.launch

private data class PowerAction(val action: String, val title: String, val description: String, val queuedMessage: String, val destructive: Boolean)

private val POWER_ACTIONS = listOf(
    PowerAction("restart-controller", "Restart controller service", "Restarts the hand controller's app; the e-ink screen restarts too.", "Restarting controller…", false),
    PowerAction("restart-indi", "Restart INDI", "The mount connection drops for a few seconds.", "Restarting INDI…", false),
    PowerAction("wifi-setup", "Restart Wi-Fi setup", "Brings the device's own setup hotspot back up.", "Restarting Wi-Fi setup…", false),
    PowerAction("reboot", "Reboot Raspberry Pi", "The app loses its connection until the Pi is back up.", "Rebooting…", true),
    PowerAction("poweroff", "Power off Raspberry Pi", "The Pi stays off until it is physically powered again.", "Powering off…", true),
)

/** Service restarts and power actions. Each needs a deliberate swipe, so a stray tap can't
 * restart or power off the device. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun PowerScreen(modifier: Modifier = Modifier, repository: JapyRepository, onBack: () -> Unit) {
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()

    Scaffold(
        modifier = modifier,
        topBar = {
            TopAppBar(
                title = { Text("Power & services") },
                navigationIcon = { IconButton(onClick = onBack) { Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back") } },
            )
        },
        snackbarHost = { SnackbarHost(snackbar) },
    ) { padding ->
        Column(
            Modifier.fillMaxSize().padding(padding).padding(16.dp).verticalScroll(rememberScrollState()),
            verticalArrangement = Arrangement.spacedBy(16.dp),
        ) {
            for (item in POWER_ACTIONS) {
                Column {
                    Text(item.title, style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)
                    Text(item.description, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    Spacer(Modifier.height(8.dp))
                    SwipeToConfirm(label = "Swipe to confirm", destructive = item.destructive) {
                        scope.launch {
                            when (val result = repository.runSystemAction(item.action)) {
                                is ApiResult.Success -> snackbar.showSnackbar(item.queuedMessage)
                                is ApiResult.Failure -> snackbar.showSnackbar(result.message)
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun SwipeToConfirm(label: String, destructive: Boolean, onConfirmed: () -> Unit) {
    val thumb = 48.dp
    val trackColor = if (destructive) MaterialTheme.colorScheme.errorContainer else MaterialTheme.colorScheme.secondaryContainer
    val thumbColor = if (destructive) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.primary
    val density = LocalDensity.current

    BoxWithConstraints(
        Modifier.fillMaxWidth().height(thumb).clip(RoundedCornerShape(thumb / 2)).background(trackColor),
    ) {
        val travelPx = with(density) { (maxWidth - thumb).toPx() }
        var offsetPx by remember { mutableFloatStateOf(0f) }

        Text(label, modifier = Modifier.align(Alignment.Center), style = MaterialTheme.typography.labelLarge)
        Box(
            Modifier
                .offset(x = with(density) { offsetPx.toDp() })
                .size(thumb)
                .clip(RoundedCornerShape(thumb / 2))
                .background(thumbColor)
                .pointerInput(travelPx) {
                    detectHorizontalDragGestures(
                        onDragEnd = {
                            val confirmed = offsetPx >= travelPx * 0.9f
                            offsetPx = 0f
                            if (confirmed) onConfirmed()
                        },
                        onDragCancel = { offsetPx = 0f },
                    ) { change, delta ->
                        change.consume()
                        offsetPx = (offsetPx + delta).coerceIn(0f, travelPx)
                    }
                },
            contentAlignment = Alignment.Center,
        ) { Icon(Icons.AutoMirrored.Filled.ArrowForward, contentDescription = null, tint = MaterialTheme.colorScheme.onPrimary) }
    }
}
