package com.japysoft.japyscope.ui.main

import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.widget.Toast
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.GridView
import androidx.compose.material.icons.filled.Home
import androidx.compose.material.icons.filled.Menu
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.Tune
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.TextButton
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.japysoft.japyscope.data.api.ApiResult
import com.japysoft.japyscope.data.api.FatalAlert
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.discovery.JapyDevice
import com.japysoft.japyscope.ui.rememberIsStarted
import com.japysoft.japyscope.ui.catalog.CatalogScreen
import com.japysoft.japyscope.ui.controls.ControlsScreen
import com.japysoft.japyscope.ui.more.MoreScreen
import com.japysoft.japyscope.ui.settings.SettingsScreen
import com.japysoft.japyscope.ui.status.StatusScreen
import com.japysoft.japyscope.ui.update.UpdateBanner
import com.japysoft.japyscope.ui.update.UpdateController
import com.japysoft.japyscope.ui.update.UpdateOverlay
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

private enum class MainTab(val label: String) {
    Home("Home"),
    Catalog("Catalog"),
    Settings("Settings"),
    Controls("Controls"),
    More("More"),
}

/** The app's main shell once a device is connected and logged in: a five-tab bottom navigation
 * bar (Home/Catalog/Settings/Controls/More). */
@Composable
fun MainScaffold(
    device: JapyDevice,
    repository: JapyRepository,
    onSwitchDevice: () -> Unit,
    onLoggedOut: () -> Unit,
) {
    var tab by remember { mutableStateOf(MainTab.Home) }
    var alert by remember { mutableStateOf<FatalAlert?>(null) }
    val scope = rememberCoroutineScope()
    val context = LocalContext.current
    val updateController = remember(repository, device) {
        UpdateController(repository, device, context.applicationContext, scope)
    }

    val started = rememberIsStarted()
    LaunchedEffect(repository, started) {
        if (!started) return@LaunchedEffect
        while (true) {
            val result = repository.fetchFatalAlert()
            if (result is ApiResult.Success) alert = result.value
            delay(15_000)
        }
    }

    Scaffold(
        bottomBar = {
            NavigationBar {
                NavigationBarItem(
                    selected = tab == MainTab.Home,
                    onClick = { tab = MainTab.Home },
                    icon = { Icon(Icons.Default.Home, contentDescription = null) },
                    label = { Text(MainTab.Home.label) },
                )
                NavigationBarItem(
                    selected = tab == MainTab.Catalog,
                    onClick = { tab = MainTab.Catalog },
                    icon = { Icon(Icons.Default.GridView, contentDescription = null) },
                    label = { Text(MainTab.Catalog.label) },
                )
                NavigationBarItem(
                    selected = tab == MainTab.Settings,
                    onClick = { tab = MainTab.Settings },
                    icon = { Icon(Icons.Default.Settings, contentDescription = null) },
                    label = { Text(MainTab.Settings.label) },
                )
                NavigationBarItem(
                    selected = tab == MainTab.Controls,
                    onClick = { tab = MainTab.Controls },
                    icon = { Icon(Icons.Default.Tune, contentDescription = null) },
                    label = { Text(MainTab.Controls.label) },
                )
                NavigationBarItem(
                    selected = tab == MainTab.More,
                    onClick = { tab = MainTab.More },
                    icon = { Icon(Icons.Default.Menu, contentDescription = null) },
                    label = { Text(MainTab.More.label) },
                )
            }
        },
    ) { padding ->
        val content = Modifier
        Column(Modifier.padding(padding)) {
        UpdateBanner(updateController)
        alert?.let { current ->
            Card(
                Modifier.fillMaxWidth().padding(8.dp),
                colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.errorContainer),
            ) {
                Column(Modifier.padding(12.dp)) {
                    Text("Controller crashed: ${current.code}", fontWeight = FontWeight.SemiBold)
                    if (current.detail.isNotBlank()) Text(current.detail, style = MaterialTheme.typography.bodySmall)
                    Row {
                        TextButton(onClick = {
                            try {
                                context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(current.issueUrl)))
                            } catch (e: ActivityNotFoundException) {
                                Toast.makeText(context, "No app available to open this link", Toast.LENGTH_SHORT).show()
                            }
                        }) { Text("Report on GitHub") }
                        TextButton(onClick = {
                            scope.launch {
                                repository.dismissFatalAlert(current.id)
                                alert = null
                            }
                        }) { Text("Dismiss") }
                    }
                }
            }
        }
        UpdateOverlay(updateController)
        Box(Modifier.weight(1f)) {
        when (tab) {
            MainTab.Home -> StatusScreen(modifier = content, repository = repository)
            MainTab.Catalog -> CatalogScreen(modifier = content, repository = repository)
            MainTab.Settings -> SettingsScreen(modifier = content, repository = repository)
            MainTab.Controls -> ControlsScreen(modifier = content, repository = repository, updateController = updateController)
            MainTab.More -> MoreScreen(
                modifier = content,
                device = device,
                repository = repository,
                onSwitchDevice = onSwitchDevice,
                onLoggedOut = onLoggedOut,
            )
        }
        // Composed after the tab content so a sub-screen's own BackHandler (which
        // is enabled only while it is open) takes priority; at a tab's root, Back
        // goes to Home and only then leaves the app.
        BackHandler(enabled = tab != MainTab.Home) { tab = MainTab.Home }
        }
        }
    }
}
