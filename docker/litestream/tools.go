// Only here so `go mod tidy` keeps Litestream's command in this module.

//go:build tools

package tools

import _ "github.com/benbjohnson/litestream/cmd/litestream"
