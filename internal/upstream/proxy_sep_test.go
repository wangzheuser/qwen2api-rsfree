package upstream

import "testing"

func TestProxyAccountName(t *testing.T) {
	cases := []struct{ name, sep, want string }{
		{"11111111-2222-3333-4444-555555555555--acct-0001", "--", "11111111-2222-3333-4444-555555555555"},
		{"acct-0001", "--", "acct-0001"},
		{"uuid--acct", "", "uuid--acct"},
		{"--acct-0001", "--", "--acct-0001"},
		{"a--b--c", "--", "a"},
	}
	for _, c := range cases {
		if got := proxyAccountName(c.name, c.sep); got != c.want {
			t.Fatalf("proxyAccountName(%q,%q)=%q want %q", c.name, c.sep, got, c.want)
		}
	}
}
