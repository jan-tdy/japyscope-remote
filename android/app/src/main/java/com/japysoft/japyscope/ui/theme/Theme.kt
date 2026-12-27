package com.japysoft.japyscope.ui.theme

import android.app.Activity
import android.os.Build
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.SideEffect
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.platform.LocalView
import androidx.core.view.WindowCompat

// Native app's own brand purple (distinct from the browser webui's blue, which keeps
// webui/static/manifest.json's #0969da -- the two surfaces no longer share one WebView, so
// there's no UI-consistency reason to also share a color scheme).
val BrandPrimary = Color(0xFF6C4FBE)
val BrandPrimaryDark = Color(0xFFCABBFF)
val BrandBackgroundLight = Color(0xFFF7F3ED)
val BrandBackgroundDark = Color(0xFF17151D)

private val LightColors = lightColorScheme(
    primary = BrandPrimary,
    onPrimary = Color.White,
    primaryContainer = Color(0xFFE6DEFF),
    onPrimaryContainer = Color(0xFF261554),
    secondaryContainer = Color(0xFFEAE1FF),
    background = BrandBackgroundLight,
    surface = Color(0xFFFCFAF7),
    surfaceVariant = Color(0xFFEDE6F9),
)

private val DarkColors = darkColorScheme(
    primary = BrandPrimaryDark,
    onPrimary = Color(0xFF362876),
    primaryContainer = Color(0xFF4A3896),
    onPrimaryContainer = Color(0xFFE6DEFF),
    secondaryContainer = Color(0xFF342A52),
    background = BrandBackgroundDark,
    surface = Color(0xFF201D28),
    surfaceVariant = Color(0xFF2B2735),
)

@Composable
fun JapyScopeTheme(
    darkTheme: Boolean = isSystemInDarkTheme(),
    content: @Composable () -> Unit,
) {
    val colorScheme = if (darkTheme) DarkColors else LightColors
    val view = LocalView.current
    if (!view.isInEditMode) {
        SideEffect {
            val window = (view.context as Activity).window
            window.statusBarColor = colorScheme.primary.toArgb()
            // The bar is painted with `primary`: dark purple in the light theme (needs light icons),
            // pale lavender in the dark theme (needs dark icons).
            WindowCompat.getInsetsController(window, view).isAppearanceLightStatusBars =
                darkTheme && Build.VERSION.SDK_INT >= Build.VERSION_CODES.M
        }
    }

    MaterialTheme(
        colorScheme = colorScheme,
        content = content,
    )
}
