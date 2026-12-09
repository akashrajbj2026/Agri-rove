"""Train the crop-suggestion Random Forest.
1) Download the free Kaggle 'Crop Recommendation Dataset' (Crop_recommendation.csv) and save it here as crop_data.csv (already included in this repo)
2) python train_model.py            -> creates crop_model.joblib (app.py loads it automatically)
Columns needed: N, P, K, temperature, ph, label  (humidity/rainfall are ignored on purpose).
N, P, K are converted to Low/Medium/High (0/1/2) by terciles of the dataset, because test kits report levels, not exact kg/ha."""
import sys, joblib, pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.model_selection import train_test_split
from sklearn.metrics import accuracy_score

df = pd.read_csv(sys.argv[1] if len(sys.argv) > 1 else "crop_data.csv")
df.columns = [c.strip() for c in df.columns]
for c in "NPK": df[c + "_lvl"] = pd.qcut(df[c].rank(method="first"), 3, labels=False)
X, y = df[["N_lvl", "P_lvl", "K_lvl", "ph", "temperature"]].values, df["label"]   # .values = plain numbers, matches how app.py calls the model
Xtr, Xte, ytr, yte = train_test_split(X, y, test_size=0.2, random_state=42, stratify=y)
m = RandomForestClassifier(n_estimators=200, random_state=42).fit(Xtr, ytr)
print("Test accuracy: %.1f%%  (report this in your paper)" % (100 * accuracy_score(yte, m.predict(Xte))))
joblib.dump(m.fit(X, y), "crop_model.joblib"); print("Saved crop_model.joblib")
