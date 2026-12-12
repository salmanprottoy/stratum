package app_test

import "testing"

// This test deliberately fails to verify ticket 05: GitHub Actions must turn
// a failing unit test red. This branch is a verification artifact and must be
// closed without merging.
func TestCIGateVerificationMustFail(t *testing.T) {
	t.Fatal("ticket 05 verification: CI must fail when a test fails")
}
