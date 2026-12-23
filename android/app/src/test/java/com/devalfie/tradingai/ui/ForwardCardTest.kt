package com.devalfie.tradingai.ui

import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import com.devalfie.tradingai.data.ForwardComparisonDto
import com.devalfie.tradingai.data.ForwardDto
import com.devalfie.tradingai.data.ForwardPointDto
import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.ui.theme.TradingTheme
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35], qualifiers = "w411dp-h891dp-xxhdpi")
class ForwardCardTest {
    @get:Rule val rule = createComposeRule()

    private val chart = "Chart of the engine against cash and a share fund since the record began"

    private fun show(f: ForwardDto) = rule.setContent { TradingTheme { ForwardCard(f) } }

    @Test fun noRecordSaysSoWithoutInventingFigures() {
        show(ForwardDto("no_record", "No record yet", "The daily record has not started.", asOf = "2027-01-04T22:00:00Z"))
        rule.onNodeWithText("No record yet").assertExists()
        rule.onNodeWithContentDescription(chart).assertDoesNotExist()
        rule.onNodeWithText("The engine").assertDoesNotExist()
    }

    @Test fun showsWhatAThousandPoundsBecameBesideEachAlternative() {
        show(
            ForwardDto(
                "unclear", "No clear answer yet", "Not beyond luck.", days = 60, trades = 4,
                first = "2027-01-04", last = "2027-03-31",
                comparisons = listOf(ForwardComparisonDto("cash", "Cash at Bank Rate", 0.012, 0.01, state = "unclear", sentence = "Too close to call.")),
                points = listOf(ForwardPointDto("2027-01-04", 0.0, 0.0, 0.0, 0.0), ForwardPointDto("2027-03-31", 0.012, 0.01, 0.03, 0.011)),
                asOf = "2027-03-31T22:00:00Z",
            ),
        )
        rule.onNodeWithText(Format.money(1012.0, "GBP")).assertExists()
        rule.onNodeWithText(Format.money(1010.0, "GBP")).assertExists()
        rule.onNodeWithText("Too close to call.").assertExists()
        rule.onNodeWithContentDescription(chart).assertExists()
    }
}
