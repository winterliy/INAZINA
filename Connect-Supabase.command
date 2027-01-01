#!/bin/zsh
set -eu
cd "${0:A:h}"
echo '기존 Supabase 복사본을 사용하도록 Mac의 DB 설정을 바꿉니다. 데이터를 다시 복사하지 않습니다.'
exec .venv/bin/python supabase/connect_mac.py
