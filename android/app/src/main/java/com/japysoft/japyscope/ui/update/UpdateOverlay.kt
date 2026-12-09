package com.japysoft.japyscope.ui.update

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Card
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties

/** Full-screen "Update in progress" view; collapses to [UpdateBanner] while the update keeps running. */
@Composable
fun UpdateOverlay(controller: UpdateController) {
    val state = controller.state ?: return
    if (state.minimized) return
    Dialog(
        onDismissRequest = { if (state.finished) controller.dismiss() else controller.minimize() },
        properties = DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = true),
    ) {
        Surface(Modifier.fillMaxSize()) {
            Column(Modifier.fillMaxSize().padding(24.dp), verticalArrangement = Arrangement.Center) {
                Text(
                    if (state.finished && state.error == null) "Update finished" else if (state.error != null) "Update failed" else "Update in progress",
                    style = MaterialTheme.typography.headlineSmall,
                )
                Spacer(Modifier.height(16.dp))
                LinearProgressIndicator(progress = { state.progress }, modifier = Modifier.fillMaxWidth())
                Spacer(Modifier.height(8.dp))
                Text(state.label, style = MaterialTheme.typography.bodySmall)
                Spacer(Modifier.height(16.dp))
                for (step in state.selected) {
                    val mark = when {
                        step in state.completed -> "✓"
                        else -> "•"
                    }
                    Text("$mark  ${step.title}", style = MaterialTheme.typography.bodySmall)
                }
                state.error?.let {
                    Spacer(Modifier.height(12.dp))
                    Text(it, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
                }
                state.note?.let {
                    Spacer(Modifier.height(12.dp))
                    Text(it, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
                Spacer(Modifier.height(24.dp))
                if (state.finished) {
                    TextButton(onClick = { controller.dismiss() }) { Text("Close") }
                } else {
                    TextButton(onClick = { controller.minimize() }) { Text("Minimize") }
                }
            }
        }
    }
}

/** Slim strip at the top of the app while a minimized update is still running. */
@Composable
fun UpdateBanner(controller: UpdateController) {
    val state = controller.state ?: return
    if (!state.minimized) return
    Card(Modifier.fillMaxWidth().padding(8.dp)) {
        Row(Modifier.padding(horizontal = 12.dp, vertical = 8.dp), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text("Update in progress", fontWeight = FontWeight.SemiBold, style = MaterialTheme.typography.bodySmall)
                Text(state.label, style = MaterialTheme.typography.labelSmall)
                Spacer(Modifier.height(4.dp))
                LinearProgressIndicator(progress = { state.progress }, modifier = Modifier.fillMaxWidth())
            }
            TextButton(onClick = { controller.expand() }) { Text("Show") }
        }
    }
}
