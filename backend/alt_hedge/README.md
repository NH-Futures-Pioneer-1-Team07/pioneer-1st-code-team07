# alt_hedge (7~8주차 삼성전자 대체지표 결합 동적 헤지)

기존 `backend/strategies/` 분봉 전략 프레임워크와 독립된 일별 동적 헤지 패키지다.  
설계 기준 문서: [docs/strategies/week07_samsung_dynamic_hedge.md](../../docs/strategies/week07_samsung_dynamic_hedge.md)

## 설치 및 단위 테스트 실행

`backend/` 폴더에서 아래 순서로 실행하면 외부 API 호출 없이 단위 테스트 57건을 바로 확인할 수 있다.

```powershell
python -m pip install -r alt_hedge/requirements.txt
$env:PYTHONPATH = "."; python -m pytest alt_hedge/tests -v
```

*(macOS/Linux: `PYTHONPATH=. python3 -m pytest alt_hedge/tests -v`)*
