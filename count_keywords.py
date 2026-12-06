import sys
import pandas as pd


def count_keywords(path, encoding="utf-8"):
    # 탭으로 구분된 txt 파일을 DataFrame으로 읽기 (모든 값을 문자열로)
    df = pd.read_csv(path, sep="\t", dtype=str, encoding=encoding)

    # L5_keyword: 비어 있지 않은 셀 1개 = 키워드 1개
    l5 = df["L5_keyword"].fillna("").str.strip()
    l5_count = int((l5 != "").sum())

    # equivalent_terms: '|'로 나눈 뒤 빈 값을 제외한 각 키워드를 모두 셈
    eq_terms = (
        df["equivalent_terms"]
        .fillna("")
        .str.split("|")
        .explode()
        .str.strip()
    )
    eq_count = int((eq_terms != "").sum())

    total = l5_count + eq_count
    print(f"L5_keyword 개수       : {l5_count}")
    print(f"equivalent_terms 개수 : {eq_count}")
    print(f"합계                  : {total}")
    return total


if __name__ == "__main__":
    file_path = sys.argv[1] if len(sys.argv) > 1 else "input.txt"
    count_keywords(file_path)
