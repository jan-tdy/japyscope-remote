package com.japysoft.japyscope.ui.main

import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.GridView
import androidx.compose.material.icons.filled.Home
import androidx.compose.material.icons.filled.Menu
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.Tune
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import com.japysoft.japyscope.data.api.JapyRepository
import com.japysoft.japyscope.discovery.JapyDevice
import com.japysoft.japyscope.ui.catalog.CatalogScreen
import com.japysoft.japyscope.ui.controls.ControlsScreen
import com.japysoft.japyscope.ui.more.MoreScreen
import com.japysoft.japyscope.ui.settings.SettingsScreen
import com.japysoft.japyscope.ui.status.StatusScreen

private enum class MainTab(val label: String) {
    Home("Home"),
    Catalog("Catalog"),
    Settings("Settings"),
    Controls("Controls"),
    More("More"),
}

/** The app's main shell once a device is connected and logged in: a 4-tab bottom navigation
 * bar (Home/Catalog/Settings/More), each tab holding its own screen state. */
@Composable
fun MainScaffold(
    device: JapyDevice,
    repository: JapyRepository,
    onSwitchDevice: () -> Unit,
    onLoggedOut: () -> Unit,
) {
    var tab by remember { mutableStateOf(MainTab.Home) }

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
        val content = Modifier.padding(padding)
        when (tab) {
            MainTab.Home -> StatusScreen(modifier = content, repository = repository)
            MainTab.Catalog -> CatalogScreen(modifier = content, repository = repository)
            MainTab.Settings -> SettingsScreen(modifier = content, repository = repository)
            MainTab.Controls -> ControlsScreen(modifier = content, repository = repository)
            MainTab.More -> MoreScreen(
                modifier = content,
                device = device,
                repository = repository,
                onSwitchDevice = onSwitchDevice,
                onLoggedOut = onLoggedOut,
            )
        }
    }
}
