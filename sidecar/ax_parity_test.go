package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

type parityFixture struct {
	TextCleaning []struct {
		Raw     string `json:"raw"`
		Cleaned string `json:"cleaned"`
	} `json:"text_cleaning"`
	TableOrdering struct {
		Frame                     []int            `json:"frame"`
		Elements                  []map[string]any `json:"elements"`
		ExpectedOrderNames        []string         `json:"expected_order_names"`
		PasswordValueMustBeAbsent bool             `json:"password_value_must_be_absent"`
	} `json:"table_ordering"`
	StaleChecks []struct {
		Name        string         `json:"name"`
		Cached      map[string]any `json:"cached"`
		Live        map[string]any `json:"live"`
		TolerancePx int            `json:"tolerance_px"`
		ExpectStale bool           `json:"expect_stale"`
	} `json:"stale_checks"`
}

func TestAXTablePythonGoParityFixture(t *testing.T) {
	fixturePath := filepath.Join("..", "tests", "fixtures", "ax_safety_parity.json")
	rawBytes, err := os.ReadFile(fixturePath)
	if err != nil {
		t.Fatalf("read parity fixture: %v", err)
	}
	var fx parityFixture
	if err := json.Unmarshal(rawBytes, &fx); err != nil {
		t.Fatalf("parse parity fixture: %v", err)
	}

	for _, tc := range fx.TextCleaning {
		got := cleanAXText(tc.Raw)
		if got != tc.Cleaned {
			t.Errorf("cleanAXText(%q) = %q, want %q", tc.Raw, got, tc.Cleaned)
		}
	}

	ordered := normalizeAXTable(fx.TableOrdering.Elements, fx.TableOrdering.Frame[0], fx.TableOrdering.Frame[1])
	if len(ordered) != len(fx.TableOrdering.ExpectedOrderNames) {
		t.Fatalf("normalizeAXTable count = %d, want %d", len(ordered), len(fx.TableOrdering.ExpectedOrderNames))
	}
	for i, wantName := range fx.TableOrdering.ExpectedOrderNames {
		gotName, _ := ordered[i]["name"].(string)
		if gotName != wantName {
			t.Errorf("ordered[%d].name = %q, want %q", i, gotName, wantName)
		}
		if ordered[i]["n"] != i+1 {
			t.Errorf("ordered[%d].n = %v, want %d", i, ordered[i]["n"], i+1)
		}
		if fx.TableOrdering.PasswordValueMustBeAbsent && gotName == "Password" {
			if _, exists := ordered[i]["value"]; exists {
				t.Errorf("password element value was not scrubbed")
			}
		}
	}

	for _, sc := range fx.StaleChecks {
		err := verifyElementNotStale(sc.Cached, sc.Live, sc.TolerancePx)
		isStale := err != nil
		if isStale != sc.ExpectStale {
			t.Errorf("stale check %q: got err=%v, want stale=%v", sc.Name, err, sc.ExpectStale)
		}
	}
}
