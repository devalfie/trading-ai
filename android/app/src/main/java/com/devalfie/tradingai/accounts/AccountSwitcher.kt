package com.devalfie.tradingai.accounts

import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue

/** Picks which account the dashboard shows. Only shown when the server has more than one. */
@Composable
fun AccountSwitcher(accounts: AccountsDto, selected: String?, onSelect: (String?) -> Unit) {
    var open by remember { mutableStateOf(false) }
    Column {
        Box {
            OutlinedButton(onClick = { open = true }) { Text("Account: ${AccountRules.label(accounts, selected)} ▾") }
            DropdownMenu(expanded = open, onDismissRequest = { open = false }) {
                accounts.books.forEach { b ->
                    val tag = AccountRules.modeTag(b).let { if (it.isEmpty()) "" else " · $it" }
                    val stale = if (b.stale) " · not updated recently" else ""
                    DropdownMenuItem(
                        text = { Text(b.label + tag + stale) },
                        onClick = { open = false; onSelect(if (b.isDefault) null else b.book) },
                    )
                }
                if (AccountRules.canShowAll(accounts)) {
                    DropdownMenuItem(text = { Text("All accounts") }, onClick = { open = false; onSelect(ALL_BOOKS) })
                }
            }
        }
        if (selected != null) {
            Text(
                "Positions and exposure for this view come from the engine's last sync; stops aren't shown. " +
                    "Controls and money still act on this engine's own account.",
                style = MaterialTheme.typography.bodySmall,
            )
        }
    }
}
