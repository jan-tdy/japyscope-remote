package com.japysoft.japyscope.ui

import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import com.japysoft.japyscope.data.api.SettingsNumberField

/** A settings number field that flags out-of-range input inline. Signed
 * fields keep the full keyboard: many decimal keypads have no minus key. */
@Composable
fun NumberSettingField(
    field: SettingsNumberField,
    value: String,
    onValueChange: (String) -> Unit,
    label: String,
    modifier: Modifier = Modifier,
) {
    val error = field.error(value)
    OutlinedTextField(
        value = value,
        onValueChange = onValueChange,
        label = { Text(label) },
        singleLine = true,
        isError = error != null,
        supportingText = error?.let { { Text(it) } },
        keyboardOptions = KeyboardOptions(
            keyboardType = if (field.allowsNegative) KeyboardType.Text else KeyboardType.Decimal,
        ),
        modifier = modifier,
    )
}
